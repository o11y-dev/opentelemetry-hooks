"""Per-invocation hook application with explicit configuration ownership."""
import contextlib
import contextvars
import importlib
import importlib.util
import importlib.metadata
import json
import logging
import os
import random
import re
import sys
import threading
import time
import urllib.parse
from dataclasses import replace
from datetime import datetime, timezone
from typing import Optional
from otel_hooks import bootstrap, enrichment
from otel_hooks.session_ownership import NativeSessionOwners
from otel_hooks.cursor_subagents import CursorSubagentBindings
from otel_hooks.streaming import plan as plan_streaming, active_agent_scope, batch_delivery_scope, defer_batch_scopes
from otel_hooks.semconv import completed_data, operation_attributes, scope_role, span_name as operation_span_name
from otel_hooks.timing import (
    PersistedIdGenerator, export_identity, new_span_id, batch_timing, branch as event_branch,
    boundaries as boundaries, matching_terminal as matching_terminal,
)
from otel_hooks.lifecycle import (
    BufferedEventDecision, ToolInvocationCorrelator, enrich_buffered_event, correlate_native_subagent_launch,
)
from otel_hooks.workspace import _collect_repository_attributes, _resolve_repository_context
from otel_hooks.identity import (
    _detect_payload_client_name, _get_event_name, _get_os_info, _normalize_ide_name,
    _resolve_client_name, _resolved_agent_engine, _set_client_identity_attributes,
)
from otel_hooks.enrichment import (
    _HOOK_SCHEMA_VERSION, _TELEMETRY_SOURCE, _apply_enrichment_attributes,
    _apply_memory_summary_attrs, _set_if_present,
)
from otel_hooks.attributes import _OBSERVATION_FIELDS as _OBSERVATION_FIELDS
from otel_hooks.capture import CapturePolicy, bound_runtime_payload
from otel_hooks.config import (
    environment_settings, merge_settings, shared_claude_settings,
    export_enforced, _coerce_env_value as _coerce_env_value,
    _headers_to_env as _headers_to_env,
    _load_mdm_config_macos as _load_mdm_config_macos,
    _load_mdm_config_windows as _load_mdm_config_windows,
    _load_json_config as _load_json_config,
    _parse_resource_attributes as _parse_resource_attributes,
    _parse_otlp_headers as _parse_otlp_headers,
)
from otel_hooks.parsers.events import (
    _COPILOT_EVENTS as _COPILOT_EVENTS,
    _WINDSURF_EVENT_ALIASES as _WINDSURF_EVENT_ALIASES,
    _INPUT_ALIASES as _INPUT_ALIASES,
    _GENERATION_START_EVENTS as _GENERATION_START_EVENTS,
    _GENERATION_END_EVENTS as _GENERATION_END_EVENTS,
    _TRACE_ID_RE as _TRACE_ID_RE,
    _SPAN_ID_RE as _SPAN_ID_RE,
    _MCP_EVENTS as _MCP_EVENTS,
)
from otel_hooks.parsers.common import (
    _EMAIL_RE as _EMAIL_RE,
    _TOKEN_RE as _TOKEN_RE,
    _HOME_RE as _HOME_RE,
    _safe_bool as _safe_bool,
    _stringify as _stringify,
    _first_present as _first_present,
    _normalize_input_data as _normalize_input_data,
    _hash_text as _hash_text,
    _lower_or_none,
    _mask_text as _mask_text,
    _text_max_chars as _text_max_chars,
    _session_key as _session_key,
    _generation_key_from_data as _generation_key_from_data,
    _parse_encoded_mcp_tool_name as _parse_encoded_mcp_tool_name,
    _normalize_mcp_event_data as _normalize_mcp_event_data,
)
from otel_hooks.parsers.models import (
    ConversationRecord as ConversationRecord,
    AgentRelationship as AgentRelationship,
    WorkspaceIdentity as WorkspaceIdentity,
    NativeTelemetryContext as NativeTelemetryContext,
    CanonicalHookEvent as CanonicalHookEvent,
)
from otel_hooks.parsers.base import (
    ProviderEventAdapter as ProviderEventAdapter,
)
from otel_hooks.parsers.cursor import (
    CursorEventAdapter as CursorEventAdapter,
)
from otel_hooks.parsers.windsurf import (
    WindsurfEventAdapter as WindsurfEventAdapter,
)
from otel_hooks.parsers.claude import (
    ClaudeEventAdapter as ClaudeEventAdapter,
)
from otel_hooks.parsers.codex import (
    CodexEventAdapter as CodexEventAdapter,
)
from otel_hooks.parsers.gemini import (
    GeminiEventAdapter as GeminiEventAdapter,
)
from otel_hooks.parsers.antigravity import (
    AntigravityEventAdapter as AntigravityEventAdapter,
)
from otel_hooks.parsers.copilot import (
    CopilotEventAdapter as CopilotEventAdapter,
)
from otel_hooks.parsers.opencode import (
    OpenCodeEventAdapter as OpenCodeEventAdapter,
)
from otel_hooks.parsers import (
    _DEFAULT_EVENT_ADAPTER as _DEFAULT_EVENT_ADAPTER,
    _PROVIDER_EVENT_ADAPTERS as _PROVIDER_EVENT_ADAPTERS,
    _get_parser,
)
from otel_hooks.serialization import (
    _JsonFormatter as _JsonFormatter,
    _span_to_dict as _span_to_dict,
)
from enrichment_connectors import (
    aggregate_generation_memory,
    merge_memory_summaries,
    normalize_memory_summary,
)

from ..model_identity import ModelIdentityResolver
from .context import (HookInvocation, RuntimeContext, RuntimeSnapshot, default_source_file, preview_limit)
from .responses import (GovernanceResponse, HookResponseAdapter, CursorHookResponseAdapter, CodexHookResponseAdapter, GeminiHookResponseAdapter, AntigravityHookResponseAdapter)
from ..config import enforced_export_environment

_MDM_DOMAIN = "dev.o11y.opentelemetry-hook"  # macOS managed preferences domain
_MDM_REGISTRY_PATH = r"SOFTWARE\Policies\OpenTelemetryHook"  # Windows registry path
_HEX_DIGITS = frozenset("0123456789abcdef")
_MANAGED_HOOK_SOURCE_ENV = "IDE_OTEL_HOOK_SOURCE"
_SESSION_START_EVENTS = {"SessionStart"}
_SESSION_END_EVENTS = {"SessionEnd"}

class SpanExportResult:
    SUCCESS = 0
    FAILURE = 1

class TraceApi:
    """Application-local provider ownership with SDK context operations."""
    def __init__(self, runtime):
        self.runtime = runtime
        self.provider = None
    def set_tracer_provider(self, provider):
        self.provider = provider
    def get_tracer_provider(self):
        return self.provider
    def get_tracer(self, name, version=None):
        return self.provider.get_tracer(name, version) if self.provider is not None else None
    def get_current_span(self):
        return self.runtime._REAL_TRACE.get_current_span() if self.runtime._REAL_TRACE is not None else None
    def set_span_in_context(self, span):
        return self.runtime._REAL_TRACE.set_span_in_context(span) if self.runtime._REAL_TRACE is not None else None

class _TraceContextFilter(logging.Filter):
    def __init__(self, runtime):
        super().__init__()
        self.runtime = runtime

    def filter(self, record: logging.LogRecord) -> bool:
        _runtime = self.runtime
        if not getattr(record, "trace_id", None) or not getattr(record, "span_id", None):
            _runtime._attach_trace_context(record)
        return True


class _DiagnosticExporter:
    """Transparent exporter decorator that records delivery success/failure."""

    def __init__(self, runtime, delegate, signal: str) -> None:
        self.runtime = runtime
        _runtime = self.runtime
        self._delegate = delegate
        self._signal = signal

    def export(self, items):
        _runtime = self.runtime
        try:
            result = self._delegate.export(items)
            success = result == _runtime.SpanExportResult.SUCCESS or getattr(result, "name", "") == "SUCCESS"
            if not success:
                _runtime._EXPORT_FAILURES.add(self._signal)
            _runtime._record_delivery_health(self._signal, success)
            return result
        except Exception as exc:
            _runtime._EXPORT_FAILURES.add(self._signal)
            _runtime._record_delivery_health(self._signal, False, exc)
            raise

    def shutdown(self, *args, **kwargs):
        _runtime = self.runtime
        return self._delegate.shutdown(*args, **kwargs)

    def force_flush(self, *args, **kwargs):
        _runtime = self.runtime
        try:
            result = self._delegate.force_flush(*args, **kwargs)
            _runtime._record_delivery_health(self._signal, result is not False)
            return result
        except Exception as exc:
            _runtime._record_delivery_health(self._signal, False, exc)
            raise


class _FileSpanExporter:
    """OTel SpanExporter that appends spans as JSONL to a file."""

    def __init__(self, runtime, path: str, expected_session_key: Optional[str] = None, *, standalone_only: bool = False) -> None:
        self.runtime = runtime
        _runtime = self.runtime
        self._path = path
        self._expected_session_key = expected_session_key
        self._standalone_only = standalone_only
        lock_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", os.path.basename(path))
        self._lock_path = os.path.join(_runtime._LOCK_DIR, f"file_exporter_{lock_name}.lock")

    def export(self, spans):
        _runtime = self.runtime
        try:
            dir_path = os.path.dirname(self._path)
            if dir_path:
                os.makedirs(dir_path, exist_ok=True)
            with _runtime._acquire_lock(self._lock_path):
                with open(self._path, "a", encoding="utf-8") as fh:
                    for span in spans:
                        standalone = _runtime._STANDALONE_FILE_IDENTITY.get()
                        if self._standalone_only and standalone != (
                                self._path, span.context.trace_id, span.context.span_id):
                            continue
                        if self._expected_session_key is not None:
                            if standalone and standalone[1:] == (span.context.trace_id, span.context.span_id):
                                continue
                            attributes = dict(span.attributes or {})
                            if attributes.get("o11y.client.session_id") != self._expected_session_key:
                                continue
                        fh.write(json.dumps(_span_to_dict(span), ensure_ascii=True, default=str) + "\n")
            return _runtime.SpanExportResult.SUCCESS
        except OSError as exc:
            _runtime._LOGGER.debug("file span exporter write failed: %s", exc)
            return _runtime.SpanExportResult.FAILURE

    def shutdown(self) -> None:
        _runtime = self.runtime
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        _runtime = self.runtime
        return True


class RuntimeApplication:
    """Coordinate one runtime without modifying process-wide configuration."""
    def __init__(self, context=None, *, source_file=None, environment=None, clock=time, telemetry_factory=None):
        self.source_file = source_file or default_source_file()
        self.context = context or RuntimeContext.create(self.source_file, environment, clock=clock)
        self.environment = dict(self.context.settings.environment)
        self.clock = self.context.clock
        self.telemetry_factory = telemetry_factory
        self._resolve_repository_context = _resolve_repository_context
        self._collect_repository_attributes = _collect_repository_attributes
        self._get_os_info = _get_os_info
        self._VENV_DIR = bootstrap.select_bootstrap_venv_dir(self._HOOK_DIR)
        self._SETUP_LOCK = os.path.join(self._HOOK_DIR, '.state', f'setup-py{sys.version_info.major}.{sys.version_info.minor}.lock')
        self._RUNTIME_HAS_OTEL_DEPENDENCIES = None
        self.trace = TraceApi(self)
        self._OTEL_MODULES_LOADED = False
        self._REAL_TRACE = None
        for name in ('NonRecordingSpan', 'Link', 'SpanContext', 'SpanKind', 'Status', 'StatusCode', 'TraceFlags', 'TraceState', 'use_span'):
            setattr(self, name, None)
        self.SpanExportResult = SpanExportResult
        self._ORJSON = importlib.import_module('orjson') if importlib.util.find_spec('orjson') is not None else None
        self._TRACING_INITIALIZED = False
        self._LOGS_INITIALIZED = False
        self._EXPORT_FAILURES = set()
        self._FILE_EXPORTER_PATHS = set()
        self._STANDALONE_FILE_IDENTITY = contextvars.ContextVar('standalone_file_identity', default=None)
        self._CONSOLE_EXPORTER_REGISTERED = False
        self._OTEL_LOG_HANDLER = None
        self._logger_provider = None
        self._LOGGER = logging.Logger('otel_hook')
        def local():
            return self._local_spans_enabled() if self._local_spans_configured() else None
        self._DEFAULT_HOOK_RESPONSE_ADAPTER = HookResponseAdapter(local)
        self._HOOK_RESPONSE_ADAPTERS = {'cursor': CursorHookResponseAdapter(local), 'codex': CodexHookResponseAdapter(local), 'gemini': GeminiHookResponseAdapter(local), 'antigravity': AntigravityHookResponseAdapter(local)}

    def getenv(self, name, default=None):
        return self.environment.get(name, default)

    def __getattr__(self, name):
        # Stateless compatibility exports are readable on an injected runtime;
        # configuration and SDK state are never copied from a facade module.
        if not name.startswith('__') and name in globals():
            return globals()[name]
        raise AttributeError(name)

    @property
    def models(self):
        configured = self.getenv('CLAUDE_MODEL') or self.getenv('ANTHROPIC_MODEL')
        key = (id(self._CAPTURE_POLICY), configured)
        if getattr(self, '_models_key', None) != key:
            self._models = ModelIdentityResolver(self._CAPTURE_POLICY, configured_model=configured, clock=self.clock)
            self._models_key = key
        return self._models

    def new_uuid(self):
        return self.context.id_source()

    def run(self, invocation=None):
        self.context = replace(self.context, invocation=invocation or HookInvocation())
        return self.main()

    def _bootstrap(self):
        if self._RUNTIME_HAS_OTEL_DEPENDENCIES is not None:
            return
        self._RUNTIME_HAS_OTEL_DEPENDENCIES = bootstrap.runtime_has_otel_dependencies()
        if not self._RUNTIME_HAS_OTEL_DEPENDENCIES:
            bootstrap.auto_provision_venv(self._VENV_DIR, self._SETUP_LOCK)
            site = bootstrap.venv_site_packages_path(self._VENV_DIR)
            if os.path.isdir(site) and site not in sys.path:
                sys.path.insert(0, site)

    def _TraceContextFilter(self):
        return _TraceContextFilter(self)
    def _DiagnosticExporter(self, *args, **kwargs):
        return _DiagnosticExporter(self, *args, **kwargs)
    def _FileSpanExporter(self, *args, **kwargs):
        return _FileSpanExporter(self, *args, **kwargs)

    @property
    def _HOOK_DIR(self):
        return self.context.paths.hook_dir
    @_HOOK_DIR.setter
    def _HOOK_DIR(self, value):
        self.context = replace(self.context, paths=replace(self.context.paths, hook_dir=value))

    @property
    def _STATE_DIR(self):
        return self.context.paths.state_dir
    @_STATE_DIR.setter
    def _STATE_DIR(self, value):
        self.context = replace(self.context, paths=replace(self.context.paths, state_dir=value))

    @property
    def _SESSION_DIR(self):
        return self.context.paths.session_dir
    @_SESSION_DIR.setter
    def _SESSION_DIR(self, value):
        self.context = replace(self.context, paths=replace(self.context.paths, session_dir=value))

    @property
    def _BATCH_DIR(self):
        return self.context.paths.batch_dir
    @_BATCH_DIR.setter
    def _BATCH_DIR(self, value):
        self.context = replace(self.context, paths=replace(self.context.paths, batch_dir=value))

    @property
    def _LOCK_DIR(self):
        return self.context.paths.lock_dir
    @_LOCK_DIR.setter
    def _LOCK_DIR(self, value):
        self.context = replace(self.context, paths=replace(self.context.paths, lock_dir=value))

    @property
    def _LOCAL_SPANS_DIR(self):
        return self.context.paths.local_spans_dir
    @_LOCAL_SPANS_DIR.setter
    def _LOCAL_SPANS_DIR(self, value):
        self.context = replace(self.context, paths=replace(self.context.paths, local_spans_dir=value))

    @property
    def _CLEANUP_MARKER(self):
        return self.context.paths.cleanup_marker
    @_CLEANUP_MARKER.setter
    def _CLEANUP_MARKER(self, value):
        self.context = replace(self.context, paths=replace(self.context.paths, cleanup_marker=value))

    @property
    def _DELIVERY_HEALTH_PATH(self):
        return self.context.paths.delivery_health_path
    @_DELIVERY_HEALTH_PATH.setter
    def _DELIVERY_HEALTH_PATH(self, value):
        self.context = replace(self.context, paths=replace(self.context.paths, delivery_health_path=value))

    @property
    def _CLI_HOOK_SOURCE(self):
        return self.context.invocation.source
    @_CLI_HOOK_SOURCE.setter
    def _CLI_HOOK_SOURCE(self, value):
        self.context = replace(self.context, invocation=replace(self.context.invocation, source=value))

    @property
    def _CLI_HOOK_EVENT(self):
        return self.context.invocation.event
    @_CLI_HOOK_EVENT.setter
    def _CLI_HOOK_EVENT(self, value):
        self.context = replace(self.context, invocation=replace(self.context.invocation, event=value))

    @property
    def _CLI_REGISTRATION_SCOPE(self):
        return self.context.invocation.registration_scope
    @_CLI_REGISTRATION_SCOPE.setter
    def _CLI_REGISTRATION_SCOPE(self, value):
        self.context = replace(self.context, invocation=replace(self.context.invocation, registration_scope=value))

    @property
    def _CAPTURE_POLICY(self):
        return self.context.settings.capture_policy
    @_CAPTURE_POLICY.setter
    def _CAPTURE_POLICY(self, value):
        self.context = replace(self.context, settings=replace(self.context.settings, capture_policy=value))
    @property
    def _POLICY_SOURCES(self):
        return dict(self.context.settings.policy_sources)
    @_POLICY_SOURCES.setter
    def _POLICY_SOURCES(self, value):
        self.context = replace(self.context, settings=replace(self.context.settings, policy_sources=value))
    @property
    def _EXPORT_DEADLINE(self):
        return self.context.budget.deadline
    @_EXPORT_DEADLINE.setter
    def _EXPORT_DEADLINE(self, value):
        self.context.budget.deadline = value
    @property
    def _ATTACH_OS_ATTRIBUTES_PER_SPAN(self):
        return self.getenv('IDE_HOOK_ATTACH_OS_PER_SPAN') == '1'
    @property
    def _CONFIG_DEFAULT(self):
        return os.path.join(self._HOOK_DIR, 'otel_config.json')

    def diagnostics(self, invocation=None):
        self.context = replace(self.context, invocation=invocation or HookInvocation())
        self._apply_config_env(self._load_config())
        try:
            version = importlib.metadata.version('opentelemetry-hooks')
        except importlib.metadata.PackageNotFoundError:
            version = 'unknown'
        endpoint = self._sanitized_exporter_endpoint(self.getenv('OTEL_EXPORTER_OTLP_ENDPOINT'))
        counts = {}
        for name, path in [('sessions', self._SESSION_DIR), ('batches', self._BATCH_DIR)]:
            counts[name] = len(os.listdir(path)) if os.path.isdir(path) else 0
        return RuntimeSnapshot({'version': version, 'executable': sys.executable},
            {'capture_mode': self._CAPTURE_POLICY.mode, 'logs_enabled': self._CAPTURE_POLICY.logs_enabled,
             'mask': self._CAPTURE_POLICY.mask}, {'endpoint': endpoint, 'protocol': self.getenv('OTEL_EXPORTER_OTLP_PROTOCOL')},
            counts, self._POLICY_SOURCES, self.context.invocation.source)

    def _load_otel_modules(self) -> bool:
        """Load OpenTelemetry modules lazily; return False when unavailable."""
        _runtime = self




        if _runtime._OTEL_MODULES_LOADED:
            return True

        otel_spec = importlib.util.find_spec("opentelemetry")
        if otel_spec is None:
            return False
        sdk_spec = importlib.util.find_spec("opentelemetry.sdk.trace.export")
        if sdk_spec is None:
            return False
        otel_api = importlib.import_module("opentelemetry")
        _runtime._REAL_TRACE = otel_api.trace
        otel_trace = importlib.import_module("opentelemetry.trace")
        _runtime.NonRecordingSpan = otel_trace.NonRecordingSpan
        _runtime.Link = otel_trace.Link
        _runtime.SpanContext = otel_trace.SpanContext
        _runtime.SpanKind = otel_trace.SpanKind
        _runtime.Status = otel_trace.Status
        _runtime.StatusCode = otel_trace.StatusCode
        _runtime.TraceFlags = otel_trace.TraceFlags
        _runtime.TraceState = otel_trace.TraceState
        _runtime.use_span = otel_trace.use_span
        sdk_export = importlib.import_module("opentelemetry.sdk.trace.export")
        _runtime.SpanExportResult = sdk_export.SpanExportResult
        _runtime._OTEL_MODULES_LOADED = True
        return True


    def _load_input(self) -> dict:
        _runtime = self
        if sys.stdin.isatty():
            print("IDE Agent OpenTelemetry Hook — pure OpenTelemetry SDK.", file=sys.stderr)
            print("", file=sys.stderr)
            print("Usage:", file=sys.stderr)
            print("    echo '{\"hook_event_name\":\"sessionStart\",\"session_id\":\"abc\"}' | python3 otel_hook.py", file=sys.stderr)
            print("", file=sys.stderr)
            print("This hook is intended to be called by an IDE (Cursor, Copilot, Claude Code) with JSON on stdin.", file=sys.stderr)
            raise SystemExit(0)
        # Hook protocols use UTF-8 even when Windows pipes default to a legacy code page.
        raw = sys.stdin.buffer.read().decode("utf-8-sig") if hasattr(sys.stdin, "buffer") else sys.stdin.read()
        if not raw.strip():
            return {}
        return _runtime._fast_json_loads(raw)


    def _fast_json_loads(self, raw: str):
        _runtime = self
        if _runtime._ORJSON is not None:
            try:
                return _runtime._ORJSON.loads(raw)
            except Exception:
                return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}


    def _first_env(self, keys: tuple[str, ...]) -> Optional[str]:
        _runtime = self
        for key in keys:
            value = _runtime.getenv(key)
            if value:
                return value
        return None


    def _state_ttl_seconds(self) -> int:
        _runtime = self
        try:
            return int(_runtime.getenv("IDE_OTEL_STATE_TTL_SECONDS", "86400"))
        except (TypeError, ValueError):
            return 86400


    def _state_cleanup_interval_seconds(self) -> int:
        _runtime = self
        try:
            return int(_runtime.getenv("IDE_OTEL_STATE_CLEANUP_INTERVAL_SECONDS", "3600"))
        except (TypeError, ValueError):
            return 3600


    def _stale_flush_session_limit(self) -> int:
        """Bound best-effort stale maintenance performed by an interactive hook."""
        _runtime = self
        try:
            return max(0, int(_runtime.getenv("IDE_OTEL_STALE_FLUSH_MAX_SESSIONS", "1")))
        except (TypeError, ValueError):
            return 1


    def _state_lock_timeout_seconds(self) -> float:
        _runtime = self
        try:
            return float(_runtime.getenv("IDE_OTEL_STATE_LOCK_TIMEOUT_SECONDS", "2"))
        except (TypeError, ValueError):
            return 2.0


    @contextlib.contextmanager
    def _acquire_lock(self, lock_path: str):
        _runtime = self
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        timeout = _runtime._state_lock_timeout_seconds()
        start = _runtime.clock.time()
        fd = None
        while True:
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                break
            except FileExistsError:
                try:
                    age = _runtime.clock.time() - os.path.getmtime(lock_path)
                    if age > max(5.0, timeout * 5):
                        os.remove(lock_path)
                except OSError:
                    pass
                if _runtime.clock.time() - start > timeout:
                    raise TimeoutError(f"timed out acquiring state lock: {lock_path}")
                _runtime.clock.sleep(0.01)
        try:
            yield
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                try:
                    os.remove(lock_path)
                except OSError:
                    pass


    def _atomic_write_json(self, path: str, payload: dict) -> None:
        _runtime = self
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp_path = f"{path}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_path, path)


    def _cleanup_state(self) -> None:
        _runtime = self
        ttl = _runtime._state_ttl_seconds()
        if ttl <= 0:
            return
        interval = _runtime._state_cleanup_interval_seconds()
        now = _runtime.clock.time()
        try:
            if os.path.exists(_runtime._CLEANUP_MARKER):
                age = now - os.path.getmtime(_runtime._CLEANUP_MARKER)
                if age < interval:
                    return
            os.makedirs(_runtime._STATE_DIR, exist_ok=True)
            with open(_runtime._CLEANUP_MARKER, "w", encoding="utf-8") as fh:
                fh.write(str(now))
        except OSError:
            return

        cutoff = now - ttl
        closed_dir = os.path.join(os.path.dirname(_runtime._SESSION_DIR), 'closed')
        if os.path.isdir(closed_dir):
            for name in os.listdir(closed_dir):
                path = os.path.join(closed_dir, name)
                try:
                    if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                        with open(path, encoding='utf-8') as stream:
                            closed = json.load(stream)
                        if isinstance(closed, dict) and isinstance(closed.get('session_id'), str):
                            with _runtime._acquire_lock(_runtime._session_lock_path(closed['session_id'])):
                                if os.path.getmtime(path) < cutoff:
                                    os.remove(path)
                except (OSError, ValueError, TypeError):
                    continue
        # Session files must survive until _flush_stale_sessions can emit their
        # pending generations and root span.  Only remove old orphan batches here.
        if os.path.isdir(_runtime._BATCH_DIR):
            for name in os.listdir(_runtime._BATCH_DIR):
                path = os.path.join(_runtime._BATCH_DIR, name)
                try:
                    if not os.path.isfile(path) or os.path.getmtime(path) >= cutoff:
                        continue
                    if name.endswith(('.quarantine.json', '.session-export.json')):
                        continue
                    if name.endswith('.identity.json') and os.path.exists(path.removesuffix('.identity.json')):
                        continue
                    key = name.removesuffix(".jsonl")
                    events = _runtime._load_batch_events(key)
                    owner = next(
                        (_session_key(entry.get("data") or {}) for entry in events if _session_key(entry.get("data") or {})),
                        None,
                    )
                    if not owner or not os.path.exists(_runtime._session_path(owner)):
                        os.remove(path)
                except OSError:
                    continue


    def _flush_stale_sessions(self, tracer) -> None:
        """Retry ended sessions and close stale sessions with bounded maintenance.

        When an IDE crashes or fails to send ``SessionEnd``, the session context
        file lingers on disk.  This function finds sessions older than the
        configured TTL and emits the missing root span before removing them, so
        that the trace tree remains complete.
        """
        _runtime = self
        ttl = _runtime._state_ttl_seconds()
        if ttl <= 0:
            return
        if not os.path.isdir(_runtime._SESSION_DIR):
            return

        session_limit = _runtime._stale_flush_session_limit()
        if session_limit <= 0:
            return

        cutoff = _runtime.clock.time() - ttl
        flushed_any = False
        paths = []
        recent = []
        for name in os.listdir(_runtime._SESSION_DIR):
            path = os.path.join(_runtime._SESSION_DIR, name)
            try:
                mtime = os.path.getmtime(path)
                if not os.path.isfile(path):
                    continue
                (paths if mtime < cutoff else recent).append((mtime, path))
            except OSError:
                continue

        # An explicit end may have failed before its immutable root export was
        # reached. Inspect only a bounded recent window for those ready retries.
        ready = []
        for mtime, path in sorted(recent, reverse=True)[:16]:
            try:
                with open(path, encoding='utf-8') as stream:
                    context = json.load(stream)
                if isinstance(context, dict) and context.get('finalizing') is True:
                    ready.append((mtime, path, context))
            except (OSError, ValueError):
                continue
        candidates = sorted(ready) + [(mtime, path, None) for mtime, path in sorted(paths)]
        for _mtime, path, ctx in candidates[:session_limit]:
            try:
                if ctx is None:
                    with open(path, "r", encoding="utf-8") as fh:
                        ctx = json.load(fh)
                if not ctx:
                    os.remove(path)
                    continue
                session_key = ctx.get('session_id')
                if not isinstance(session_key, str) or not session_key:
                    session_key = os.path.basename(path).removesuffix('.json')
                if os.path.abspath(_runtime._session_path(session_key)) != os.path.abspath(path):
                    continue
                ide = ctx.get("ide", "unknown")
                if _runtime._local_spans_enabled():
                    _runtime._enable_file_exporter(
                        _runtime._local_span_path(session_key),
                        expected_session_key=session_key,
                    )
                if _runtime._finalize_session(tracer, session_key, ctx, ide):
                    flushed_any = True
                    _runtime._LOGGER.info("Flushed stale session %s", session_key)
            except Exception:
                continue
        if flushed_any:
            _runtime._LOGGER.info("Finished stale-session finalization")


    def _resolve_log_level(self) -> int:
        _runtime = self
        for key in ("IDE_OTEL_LOG_LEVEL", "LOG_LEVEL", "LOGLEVEL"):
            value = _runtime.getenv(key)
            if value:
                return getattr(logging, value.upper(), logging.WARNING)
        return logging.WARNING


    def _attach_trace_context(self, record: logging.LogRecord) -> None:
        _runtime = self
        trace_id = "0"
        span_id = "0"
        if _runtime.trace is not None:
            try:
                span = _runtime.trace.get_current_span()
                if span is not None:
                    ctx = span.get_span_context()
                    if ctx is not None and ctx.is_valid:
                        trace_id = f"{ctx.trace_id:032x}"
                        span_id = f"{ctx.span_id:016x}"
            except Exception:
                pass
        record.trace_id = trace_id
        record.span_id = span_id


    def _configure_logging(self) -> None:
        _runtime = self
        if _runtime._LOGGER.handlers:
            return
        level = _runtime._resolve_log_level()
        log_path = _runtime.getenv(
            "IDE_OTEL_LOG_FILE",
            os.path.join(_runtime._HOOK_DIR, "otel_hook.log"),
        )
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            handler = logging.FileHandler(log_path)
            handler.setFormatter(_JsonFormatter())
            handler.addFilter(_runtime._TraceContextFilter())
            _runtime._LOGGER.addHandler(handler)
            _runtime._LOGGER.setLevel(level)
            _runtime._LOGGER.propagate = False
            _runtime._attach_otel_sdk_logging(handler, level)
        except Exception:
            pass


    def _log_with_span(self, logger: logging.Logger, level: int, span, message: str, *args) -> None:
        """Log with explicit trace/span ids from a span object."""
        _runtime = self
        try:
            ctx = span.get_span_context() if span is not None else None
            if ctx is not None and ctx.is_valid:
                logger.log(
                    level, message, *args,
                    extra={
                        "trace_id": f"{ctx.trace_id:032x}",
                        "span_id": f"{ctx.span_id:016x}",
                    },
                )
                return
        except Exception:
            pass
        logger.log(level, message, *args)


    def _attach_otel_sdk_logging(self, handler: logging.Handler, level: int) -> None:
        """Route OTel SDK/exporter logs into the hook log file."""
        _runtime = self
        for name in (
            "opentelemetry",
            "opentelemetry.sdk",
            "opentelemetry.exporter",
            "opentelemetry.exporter.otlp",
        ):
            logger = logging.getLogger(name)
            logger.setLevel(level)
            if handler not in logger.handlers:
                logger.addHandler(handler)
            logger.propagate = False


    @contextlib.contextmanager
    def _span_context(self, span):
        _runtime = self
        if _runtime.use_span is None:
            yield
            return
        with _runtime.use_span(span, end_on_exit=False):
            yield


    def _load_mdm_config(self) -> dict:
        """Read managed configuration pushed by MDM (macOS or Windows).

        macOS: reads managed preferences plist files directly via ``plistlib``.
        Windows: reads string values from HKLM registry under *_MDM_REGISTRY_PATH*.

        Returns a dict of key/value pairs (may be empty).  Never raises.
        """
        _runtime = self
        if sys.platform == "darwin":
            return _load_mdm_config_macos()
        if sys.platform == "win32":
            return _load_mdm_config_windows()
        return {}


    def _find_example_config(self) -> str:
        """Return the path to ``otel_config.example.json``, or ``''`` if not found.

        Search order:
        1. Next to ``__file__`` (source checkout / directly-copied script).
        2. ``{sys.prefix}/share/opentelemetry-hooks/`` (pip-installed package).
        """
        _runtime = self
        # Source-checkout or script-copy layout.
        candidate = os.path.join(os.path.dirname(os.path.abspath(_runtime.source_file)), "otel_config.example.json")
        if os.path.exists(candidate):
            return candidate

        # pip-installed layout: data-files land under {prefix}/share/opentelemetry-hooks/
        seen: set = set()
        for prefix in [sys.prefix, sys.exec_prefix]:
            if prefix in seen:
                continue
            seen.add(prefix)
            p = os.path.join(prefix, "share", "opentelemetry-hooks", "otel_config.example.json")
            if os.path.exists(p):
                return p

        return ""


    def _load_config(self) -> dict:
        _runtime = self
        path = _runtime.getenv("IDE_OTEL_CONFIG", _runtime._CONFIG_DEFAULT)
        if not os.path.isabs(path):
            path = os.path.join(_runtime._HOOK_DIR, path)
        if not os.path.exists(path):
            example = _runtime._find_example_config()
            if example:
                try:
                    import shutil
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    shutil.copy2(example, path)
                except OSError:
                    pass
            if not os.path.exists(path):
                config = {}
            else:
                config = _load_json_config(path)
        else:
            config = _load_json_config(path)
        # MDM settings override JSON config (IT admin policy takes precedence)
        mdm = _runtime._load_mdm_config()
        shared_options = merge_settings(config, mdm).get("claude", {})
        if not isinstance(shared_options, dict):
            raise ValueError("claude configuration must be an object")
        sources = {}
        if shared_options.get("shared_config") is True and _runtime._CLI_HOOK_SOURCE == "claude":
            shared, sources = shared_claude_settings(managed_only=export_enforced(mdm))
            # Explicit hook settings override imported defaults. Enforced MDM settings
            # use only the shared source and administrator values, never local JSON.
            config = merge_settings(shared, config)
            if export_enforced(mdm):
                mdm = merge_settings(shared, mdm)
        if _safe_bool(_runtime.getenv("IDE_OTEL_SKIP_MDM", "")):
            mdm = {key: value for key, value in mdm.items()
                   if key in {"capture", "logs"} or export_enforced(mdm)}
        if mdm:
            config = merge_settings(config, mdm)
            config["_managed"] = mdm
        if mdm or sources:
            config["_policy_sources"] = {
                "managed": bool(mdm), "export_enforced": export_enforced(mdm),
                "claude_settings": sorted(set(sources.values())),
            }
        return config


    def _apply_config_env(self, config: dict) -> None:
        _runtime = self

        _runtime._POLICY_SOURCES = config.get("_policy_sources", {})
        managed = config.get("_managed", {})
        settings = environment_settings(config)
        settings.update(environment_settings(managed))
        for key, value in settings.items():
            _runtime.environment.setdefault(key, _coerce_env_value(key, value))
        _runtime.environment = enforced_export_environment(managed, _runtime.environment)
        # Managed capture/log restrictions cannot be loosened by local environment.
        restrictions = {key: value for key, value in managed.items() if key in {"capture", "logs"}}
        if isinstance(restrictions.get("capture"), dict) and "mode" in restrictions["capture"]:
            # A managed selected-content mode with no include list permits metadata
            # only; do not inherit a user's content allowlist.
            restrictions["capture"] = {"include": [], **restrictions["capture"]}
        for key, value in environment_settings(restrictions).items():
            _runtime.environment[key] = _coerce_env_value(key, value)
        effective = merge_settings(config, restrictions)
        _runtime._CAPTURE_POLICY = replace(
            CapturePolicy.from_config(effective),
            mask=_safe_bool(_runtime.getenv('IDE_OTEL_MASK_PROMPTS', 'false')),
            logs_enabled=_safe_bool(_runtime.getenv('IDE_OTEL_ENABLE_LOGS', 'false')),
            user_identity=_safe_bool(_runtime.getenv('IDE_OTEL_CAPTURE_USER_IDENTITY', 'false')),
        )
        # Keep old queues separate so stricter policy never replays old content.
        # Local span paths stay stable for Reflect's existing watcher.

        _runtime.context = replace(_runtime.context, settings=replace(_runtime.context.settings,
            environment=_runtime.environment, text_preview_max_chars=preview_limit(_runtime.environment)))
        policy_dir = os.path.join(_runtime._STATE_DIR, "capture", _runtime._CAPTURE_POLICY.fingerprint)
        _runtime._SESSION_DIR = os.path.join(policy_dir, "sessions")
        _runtime._BATCH_DIR = os.path.join(policy_dir, "batches")
        _runtime._LOCK_DIR = os.path.join(policy_dir, "locks")


    def _sanitized_exporter_endpoint(self, endpoint: Optional[str]) -> Optional[str]:
        _runtime = self
        if not isinstance(endpoint, str) or not endpoint.strip():
            return None
        value = endpoint.strip()
        parsed = urllib.parse.urlsplit(value if "://" in value else f"grpc://{value}")
        if not parsed.hostname:
            return None
        scheme = parsed.scheme if "://" in value else "grpc"
        authority = parsed.hostname
        try:
            if parsed.port:
                authority = f"{authority}:{parsed.port}"
        except ValueError:
            return None
        return f"{scheme}://{authority}"


    def _load_delivery_health(self) -> dict:
        _runtime = self
        try:
            with open(_runtime._DELIVERY_HEALTH_PATH, "r", encoding="utf-8") as fh:
                value = json.load(fh)
                return value if isinstance(value, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}


    def _record_delivery_health(self, signal: str, success: bool, error: Optional[BaseException] = None) -> None:
        """Persist bounded, sanitized exporter health for ``otel-hook doctor``."""
        _runtime = self
        try:
            with _runtime._acquire_lock(os.path.join(_runtime._LOCK_DIR, "delivery_health.lock")):
                health = _runtime._load_delivery_health()
                health["schema_version"] = 1
                health["updated_at_ns"] = _runtime.clock.time_ns()
                signals = health.setdefault("signals", {})
                record = signals.setdefault(signal, {})
                key = "last_success_at_ns" if success else "last_failure_at_ns"
                record[key] = _runtime.clock.time_ns()
                record["endpoint"] = _runtime._sanitized_exporter_endpoint(
                    _runtime._derive_logs_endpoint() if signal == "logs" else _runtime.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
                )
                if success:
                    record.pop("last_error", None)
                elif error is not None:
                    error_text = str(error)
                    record["last_error"] = {
                        "type": type(error).__name__,
                        "message_length": len(error_text),
                        "message_sha256": _hash_text(error_text),
                    }
                else:
                    record["last_error"] = {"type": "ExportFailure"}
                _runtime._atomic_write_json(_runtime._DELIVERY_HEALTH_PATH, health)
        except (OSError, TimeoutError):
            pass


    def _hook_distro_attributes(self) -> dict:
        _runtime = self
        attrs = {"telemetry.distro.name": "opentelemetry-hooks"}
        try:
            attrs["telemetry.distro.version"] = importlib.metadata.version("opentelemetry-hooks")
        except importlib.metadata.PackageNotFoundError:
            pass
        return attrs


    def _init_sdk_tracer_provider(self, resource_attrs: dict, disable_batch: bool) -> bool:
        """Configure the OTel SDK TracerProvider with OTLP exporter.

        When no OTLP endpoint is configured and local spans are enabled,
        creates a bare TracerProvider (no OTLP exporter) so the file exporter
        can be attached later without wasted network calls.
        """
        _runtime = self
        if not _runtime._load_otel_modules():
            _runtime._LOGGER.error("opentelemetry-sdk not importable")
            return False

        try:
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider as SDKTracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
        except ImportError as exc:
            _runtime._LOGGER.error("opentelemetry-sdk not importable: %s", exc)
            return False

        protocol = (_runtime.getenv("OTEL_EXPORTER_OTLP_PROTOCOL") or "grpc").lower()
        endpoint = _runtime.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
        headers = _parse_otlp_headers(_runtime.getenv("OTEL_EXPORTER_OTLP_HEADERS", ""))

        if not endpoint and _runtime._local_spans_enabled():
            sdk_provider = SDKTracerProvider(resource=Resource.create(resource_attrs), id_generator=PersistedIdGenerator(), shutdown_on_exit=_runtime._EXPORT_DEADLINE is None)
            _runtime.trace.set_tracer_provider(sdk_provider)
            _runtime._LOGGER.info("SDK TracerProvider ready (file-only mode, no OTLP endpoint)")
            return True

        exporter = None
        if protocol == "grpc":
            try:
                from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
                insecure = _safe_bool(_runtime.getenv("OTEL_EXPORTER_OTLP_INSECURE", "true"))
                exporter = OTLPSpanExporter(endpoint=endpoint, headers=headers, insecure=insecure)
            except ImportError as exc:
                _runtime._LOGGER.warning("gRPC exporter unavailable: %s — falling back to http/protobuf", exc)
                protocol = "http/protobuf"

        if exporter is None:
            try:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
                exporter = OTLPSpanExporter(endpoint=endpoint, headers=headers)
            except ImportError as exc:
                _runtime._LOGGER.error("No OTLP exporter available: %s", exc)
                return False

        exporter = _runtime._DiagnosticExporter(exporter, "traces")

        sdk_provider = SDKTracerProvider(resource=Resource.create(resource_attrs), id_generator=PersistedIdGenerator(), shutdown_on_exit=_runtime._EXPORT_DEADLINE is None)
        if disable_batch and _runtime._EXPORT_DEADLINE is None:
            sdk_provider.add_span_processor(SimpleSpanProcessor(exporter))
        else:
            sdk_provider.add_span_processor(BatchSpanProcessor(exporter))
        _runtime.trace.set_tracer_provider(sdk_provider)
        _runtime._LOGGER.info("SDK TracerProvider ready (protocol=%s endpoint=%s)", protocol, endpoint)
        return True


    def _derive_logs_endpoint(self) -> Optional[str]:
        """Derive the OTLP logs endpoint from config.

        Priority:
        1. Explicit ``OTEL_EXPORTER_OTLP_LOGS_ENDPOINT``
        2. Replace ``/v1/traces`` → ``/v1/logs`` in the traces endpoint
        3. Fall back to the base OTLP endpoint (gRPC uses same host for all signals)
        """
        _runtime = self
        explicit = _runtime.getenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT")
        if explicit:
            return explicit
        base = _runtime.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
        if base.endswith("/v1/traces"):
            return base.rsplit("/v1/traces", 1)[0] + "/v1/logs"
        return base or None


    def _init_sdk_logger_provider(self, resource_attrs: dict, disable_batch: bool) -> bool:
        """Configure the OTel SDK LoggerProvider with OTLP log exporter."""
        _runtime = self

        try:
            from opentelemetry.sdk._logs import LoggerProvider
            from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, SimpleLogRecordProcessor
            from opentelemetry.sdk.resources import Resource
            from otel_hooks.serialization import CallbackLogTimeMixin, get_logging_handler
            LoggingHandler = get_logging_handler()
        except ImportError as exc:
            _runtime._LOGGER.warning("OTel log export unavailable; install opentelemetry-hooks[logs] (%s)", type(exc).__name__)
            return False

        protocol = (_runtime.getenv("OTEL_EXPORTER_OTLP_PROTOCOL") or "grpc").lower()
        endpoint = _runtime._derive_logs_endpoint()
        headers = _parse_otlp_headers(_runtime.getenv("OTEL_EXPORTER_OTLP_HEADERS", ""))

        exporter = None
        if protocol == "grpc":
            try:
                from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
                insecure = _safe_bool(_runtime.getenv("OTEL_EXPORTER_OTLP_INSECURE", "true"))
                kwargs = {"headers": headers, "insecure": insecure}
                if endpoint:
                    kwargs["endpoint"] = endpoint
                exporter = OTLPLogExporter(**kwargs)
            except ImportError as exc:
                _runtime._LOGGER.warning("gRPC log exporter unavailable: %s — falling back to http/protobuf", exc)
                protocol = "http/protobuf"

        if exporter is None:
            try:
                from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
                kwargs = {"headers": headers}
                if endpoint:
                    kwargs["endpoint"] = endpoint
                exporter = OTLPLogExporter(**kwargs)
            except ImportError as exc:
                _runtime._LOGGER.error("No OTLP log exporter available: %s", exc)
                return False

        exporter = _runtime._DiagnosticExporter(exporter, "logs")

        resource = Resource.create(resource_attrs)
        logger_provider = LoggerProvider(resource=resource, shutdown_on_exit=_runtime._EXPORT_DEADLINE is None)
        if disable_batch and _runtime._EXPORT_DEADLINE is None:
            logger_provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
        else:
            logger_provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
        _runtime._logger_provider = logger_provider

        # Retain original observation/event times, including sub-microsecond precision.
        class CallbackLoggingHandler(CallbackLogTimeMixin, LoggingHandler):
            def emit(self, record):
                logger_provider.get_logger(record.name, version=_runtime._hook_distro_attributes().get('telemetry.distro.version')).emit(self._translate(record))

        _runtime._OTEL_LOG_HANDLER = CallbackLoggingHandler(level=logging.DEBUG, logger_provider=logger_provider)
        _runtime._LOGS_INITIALIZED = True
        _runtime._LOGGER.info("SDK LoggerProvider ready (protocol=%s endpoint=%s)", protocol, endpoint)
        return True


    def _enable_console_exporter(self) -> None:
        _runtime = self

        if _runtime._CONSOLE_EXPORTER_REGISTERED:
            return
        try:
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor
        except ImportError as exc:
            _runtime._LOGGER.warning("Console exporter unavailable: %s", exc)
            return
        provider = _runtime.trace.get_tracer_provider()
        if isinstance(provider, TracerProvider):
            provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
            _runtime._CONSOLE_EXPORTER_REGISTERED = True


    def _enable_console_log_exporter(self) -> None:
        """Add a console exporter to the LoggerProvider for debugging."""
        _runtime = self
        try:
            from opentelemetry.sdk._logs import LoggerProvider as SDKLoggerProvider
            from opentelemetry.sdk._logs.export import SimpleLogRecordProcessor
            # Use the non-deprecated name if available (OTel SDK >= 1.39)
            try:
                from opentelemetry.sdk._logs.export import ConsoleLogRecordExporter as ConsoleExporter
            except ImportError:
                from opentelemetry.sdk._logs.export import ConsoleLogExporter as ConsoleExporter
        except ImportError:
            return
        provider = _runtime._logger_provider
        if isinstance(provider, SDKLoggerProvider):
            provider.add_log_record_processor(SimpleLogRecordProcessor(ConsoleExporter()))


    def _enable_file_exporter(self, path: str, expected_session_key: Optional[str] = None, *, standalone_only: bool = False) -> None:
        """Add a file span exporter to the TracerProvider for local span persistence."""
        _runtime = self
        if path in _runtime._FILE_EXPORTER_PATHS:
            return
        try:
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        except ImportError as exc:
            _runtime._LOGGER.warning("File exporter unavailable: %s", exc)
            return
        provider = _runtime.trace.get_tracer_provider()
        if isinstance(provider, TracerProvider):
            provider.add_span_processor(
                SimpleSpanProcessor(
                    _runtime._FileSpanExporter(path, expected_session_key=expected_session_key, standalone_only=standalone_only),
                )
            )
            _runtime._FILE_EXPORTER_PATHS.add(path)


    def _flush_signal(self, provider, signal: str, timeout_millis: int) -> bool:
        """Bound SDK flush waits for short hooks, including SDKs ignoring timeout."""
        _runtime = self
        result = [False]

        def flush() -> None:
            try:
                result[0] = not hasattr(provider, "force_flush") or provider.force_flush(
                    timeout_millis=timeout_millis,
                ) is not False
            except Exception as exc:
                _runtime._LOGGER.warning("%s force_flush failed: %s", signal, exc)

        if _runtime._EXPORT_DEADLINE is None:
            flush()
        else:
            remaining = min(timeout_millis / 1000, _runtime._EXPORT_DEADLINE - _runtime.clock.monotonic())
            if remaining <= 0:
                return False
            worker = threading.Thread(target=flush, daemon=True)
            worker.start()
            worker.join(remaining)
            if worker.is_alive():
                return False
        # SDK flush success only means the queue drained, not that export succeeded.
        return result[0] and signal not in _runtime._EXPORT_FAILURES


    def _force_flush_provider(self,
        timeout_millis: int = 500,
        *,
        authoritative_signal: Optional[str] = None,
    ) -> bool:
        """Flush the SDK TracerProvider and LoggerProvider to push pending data.

        Short Codex hooks enforce the timeout independently of SDK behavior.
        Batch lifecycle callers use traces as the
        authoritative signal so a best-effort log failure cannot replay spans that
        were already exported successfully.
        """
        _runtime = self
        trace_success = _runtime._flush_signal(_runtime.trace.get_tracer_provider(), "traces", timeout_millis)
        log_success = True
        if _runtime._LOGS_INITIALIZED:
            log_success = _runtime._flush_signal(_runtime._logger_provider, "logs", timeout_millis)
        if authoritative_signal == "traces":
            return trace_success
        if authoritative_signal == "logs":
            return log_success
        return trace_success and log_success


    def _init_tracing(self,
        ide: str = "cursor",
        client_name: Optional[str] = None,
        resource_attributes: Optional[dict] = None,
    ) -> bool:
        _runtime = self

        if _runtime._TRACING_INITIALIZED:
            return True
        if not _runtime._load_otel_modules():
            _runtime._LOGGER.error("opentelemetry-sdk not installed; tracing disabled.")
            return False

        service_name = _runtime.getenv("IDE_OTEL_SERVICE_NAME")
        if service_name and not _runtime.getenv("OTEL_SERVICE_NAME"):
            _runtime.environment["OTEL_SERVICE_NAME"] = service_name

        app_name = _runtime.getenv("IDE_OTEL_APP_NAME") or _runtime.getenv("OTEL_SERVICE_NAME") or "ide-agent"
        resolved_client_name = client_name or ide
        resource_attrs = _parse_resource_attributes(_runtime.getenv("OTEL_RESOURCE_ATTRIBUTES", ""))
        if isinstance(resource_attributes, dict):
            for key, value in resource_attributes.items():
                if key and value is not None:
                    resource_attrs.setdefault(key, value)
        resource_attrs.setdefault("service.name", app_name)
        resource_attrs.setdefault("o11y.client.name", resolved_client_name)
        if ide != resolved_client_name:
            resource_attrs.setdefault("o11y.client.wrapper", ide)
        resource_attrs.update(_runtime._hook_distro_attributes())
        resource_attrs.setdefault("o11y.client.telemetry_source", _TELEMETRY_SOURCE)
        resource_attrs["o11y.client.hook_schema_version"] = _HOOK_SCHEMA_VERSION

        # OS / host resource attributes (OTel semantic conventions)
        os_info = _runtime._get_os_info()
        for attr_key, attr_val in os_info.items():
            resource_attrs.setdefault(attr_key, attr_val)

        resource_attrs_str = ",".join(f"{k}={v}" for k, v in resource_attrs.items())
        _runtime.environment["OTEL_RESOURCE_ATTRIBUTES"] = resource_attrs_str
        _runtime._LOGGER.debug("Set OTEL_RESOURCE_ATTRIBUTES: %s", resource_attrs_str)

        disable_batch = _safe_bool(_runtime.getenv("IDE_OTEL_DISABLE_BATCH", ""))

        if not _runtime._init_sdk_tracer_provider(resource_attrs, disable_batch):
            return False

        # Init OTel Logs (LoggerProvider + OTLP log exporter)
        if _safe_bool(_runtime.getenv("IDE_OTEL_ENABLE_LOGS", "false")):
            if not _runtime._init_sdk_logger_provider(resource_attrs, disable_batch):
                _runtime._LOGGER.warning("OTel Logs init failed — continuing with traces only")

        endpoint = _runtime.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
        protocol = _runtime.getenv("OTEL_EXPORTER_OTLP_PROTOCOL")
        service = _runtime.getenv("OTEL_SERVICE_NAME")
        headers = _runtime.getenv("OTEL_EXPORTER_OTLP_HEADERS", "")
        _runtime._LOGGER.info(
            "OTEL ready: endpoint=%s protocol=%s service=%s ide=%s headers_present=%s logs=%s",
            endpoint, protocol, service, ide, "yes" if headers else "no",
            "yes" if _runtime._LOGS_INITIALIZED else "no",
        )
        if not endpoint:
            _runtime._LOGGER.warning("OTEL_EXPORTER_OTLP_ENDPOINT not set — exports may fail")
        if _safe_bool(_runtime.getenv("IDE_OTEL_DEBUG_CONSOLE", "")):
            _runtime._enable_console_exporter()
            if _runtime._LOGS_INITIALIZED:
                _runtime._enable_console_log_exporter()

        _runtime._TRACING_INITIALIZED = True
        return True


    def _event_adapter_for(self, ide: str) -> ProviderEventAdapter:
        _runtime = self
        return _get_parser(ide, capture_policy=_runtime._CAPTURE_POLICY,
                           preview_limit=self.context.settings.text_preview_max_chars)


    def _apply_operation_status(self, span, event_name: str, data: dict) -> None:
        """Set OTel status for real failures without leaking error descriptions."""
        _runtime = self
        if _runtime._operation_failed(event_name, data) and _runtime.Status is not None and _runtime.StatusCode is not None and hasattr(span, "set_status"):
            error = data.get('error')
            error_type = data.get('error_type') or (error.get('type') if isinstance(error, dict) else None)
            span.set_attribute('error.type', error_type if isinstance(error_type, str) and error_type else '_OTHER')
            span.set_status(_runtime.Status(_runtime.StatusCode.ERROR))


    def _operation_failed(self, event_name: str, data: dict) -> bool:
        _runtime = self
        if data.get('is_interrupt'):
            return False
        status = _lower_or_none(data.get('status') or data.get('mcp_status'))
        return bool(data.get('_hook_failure_observed') or event_name in {'ErrorOccurred', 'PostToolUseFailure', 'StopFailure'}
                    or data.get('error') is not None
                    or (type(data.get('error_length')) in (int, float) and data['error_length'] > 0)
                    or status in {'error', 'failed', 'failure'}
                    or (type(data.get('exit_code')) is int and data['exit_code'] != 0))


    def _get_otel_logger(self, name: str) -> logging.Logger:
        """Get or create a Python logger with the OTel log bridge handler attached."""
        _runtime = self
        logger = logging.getLogger(f"otel_hook.{name}")
        logger.propagate = False
        if _runtime._OTEL_LOG_HANDLER is not None and _runtime._OTEL_LOG_HANDLER not in logger.handlers:
            logger.addHandler(_runtime._OTEL_LOG_HANDLER)
            logger.setLevel(logging.DEBUG)
        return logger


    def _inject_trace_context(self, attrs: dict) -> tuple:
        """Inject trace_id and span_id from the current active span into attrs.

        This ensures trace context appears as explicit log attributes in the OTLP
        export — not just as OTel log record metadata — so backends like Coralogix
        surface them as searchable, first-class fields.

        Returns (trace_id, span_id) strings for embedding in log message bodies.
        """
        _runtime = self
        tid, sid = "0", "0"
        if _runtime.trace is None:
            return tid, sid
        try:
            span = _runtime.trace.get_current_span()
            if span is not None:
                ctx = span.get_span_context()
                if ctx is not None and ctx.is_valid:
                    tid = f"{ctx.trace_id:032x}"
                    sid = f"{ctx.span_id:016x}"
                    attrs["trace_id"] = tid
                    attrs["span_id"] = sid
        except Exception:
            pass
        return tid, sid


    def _emit_event_log(self, event_name: str, data: dict) -> None:
        """Export one policy-filtered JSON body under the active hook span."""
        _runtime = self
        body = data.get("_hook_log_body")
        if not _runtime._LOGS_INITIALIZED or body is None:
            return
        attrs = {
            "o11y.client.hook.event": event_name,
            "o11y.client.telemetry_source": _TELEMETRY_SOURCE,
        }
        for source, target in (("_hook_event_id", "hook.event_id"), ("session_id", "session_id"),
                               ("conversation_id", "conversation_id"), ("turn_id", "turn_id"),
                               ("generation_id", "generation_id")):
            if data.get(source) is not None:
                attrs[f"o11y.client.{target}"] = data[source]
        _runtime._inject_trace_context(attrs)
        if data.get('_hook_provider_adapter'):
            attrs['o11y.client.hook.provider_adapter'] = data['_hook_provider_adapter']
        invocation = data.get('tool_use_id') or data.get('tool_call_id') or data.get('call_id')
        if invocation is not None:
            attrs['gen_ai.tool.call.id'] = invocation
        for key in ('event', 'observed'):
            value = data.get('_hook_' + ('event_time_ns' if key == 'event' else 'observed_time_ns'))
            if type(value) is int:
                attrs['o11y.time.' + key + '_ns'] = value
        attrs['o11y.client.hook_schema_version'] = _HOOK_SCHEMA_VERSION
        attrs['o11y.capture.mode'] = _runtime._CAPTURE_POLICY.mode
        attrs['o11y.capture.policy_id'] = _runtime._CAPTURE_POLICY.fingerprint
        for key in ('tool_use_id', 'tool_call_id', 'agent_id'):
            if data.get(key) is not None:
                attrs['o11y.client.' + key] = data[key]
        record = logging.LogRecord('otel_hook.hooks', logging.ERROR if _runtime._operation_failed(event_name, data) else logging.INFO,
                                   '', 0, body, (), None)
        if data.get('_hook_event_time_ns') is not None:
            record.created = data['_hook_event_time_ns'] / 1e9
        record.__dict__.update(attrs)
        _runtime._get_otel_logger('hooks').handle(record)


    def _detect_ide_from_process_tree(self) -> Optional[str]:
        """Walk the parent process chain to detect the outermost IDE.

        This is the most reliable detection method because it inspects the
        actual process hierarchy rather than relying on environment variables
        (which leak across embedded agents) or payload heuristics.

        Typical process chains:
          Cursor session:  otel-hook → node → Cursor Helper → Cursor.app
          Claude terminal: otel-hook → claude → zsh → iTerm/Terminal
          VS Code:         otel-hook → node → Code Helper → Code.app

        Not cached — each hook invocation is a fresh process so there is no
        reuse concern.  The walk costs ~10 ms (5–8 ps calls), negligible
        compared to Python startup.
        """
        _runtime = self
        # Managed registrations identify their source explicitly. Windows has no ps;
        # unmanaged hooks continue through the environment and payload fallbacks.
        if sys.platform == "win32":
            return None
        try:
            import subprocess as _sp
            pid = os.getpid()
            for _ in range(20):
                if not pid or pid <= 1:
                    break
                out = _sp.check_output(
                    ["ps", "-p", str(pid), "-o", "ppid=,comm="],
                    text=True, timeout=2,
                ).strip()
                if not out:
                    break
                parts = out.split(None, 1)
                ppid = int(parts[0])
                comm = parts[1].lower() if len(parts) > 1 else ""

                if "cursor" in comm:
                    return "cursor"
                if "opencode" in comm:
                    return "opencode"
                if comm.endswith("codex") or comm.endswith("/codex") or "codex" in comm:
                    return "codex"
                if ("code helper" in comm or comm.endswith("/code") or
                        "visual studio code" in comm):
                    return "copilot"
                if comm.endswith("claude") or comm.endswith("/claude"):
                    return "claude"

                pid = ppid
        except Exception:
            # Best-effort IDE detection: failures should not break the hook.
            logging.debug("Failed to detect IDE from process tree; returning None.", exc_info=True)
        return None


    def _detect_ide(self, data: dict) -> str:
        """Detect which IDE is calling this hook.

        Detection order (highest to lowest confidence):
        1. Managed hook source flag stamped by `otel-hook setup` (for example --codex)
        2. Managed hook source env from legacy setup-generated configs
        3. Explicit override via IDE_OTEL_IDE_NAME env var
        4. Process tree inspection fallback for legacy/unmanaged hooks
        5. Self-reported payload fields (ide_name, ide, client, source_app)
        6. Heuristic fallback (Claude env/payload/event casing, Cursor fields)
        7. Default: cursor
        """
        _runtime = self
        # Level 1: explicit source flag stamped into hook command by setup_*.
        cli_source = _normalize_ide_name(_runtime._CLI_HOOK_SOURCE)
        if cli_source:
            return cli_source

        # Level 2: env source stamped by older setup_* versions.
        managed_source = _normalize_ide_name(_runtime.getenv(_MANAGED_HOOK_SOURCE_ENV))
        if managed_source:
            return managed_source

        # Level 3: Explicit override from hook config env block.
        override = _normalize_ide_name(_runtime.getenv("IDE_OTEL_IDE_NAME"))
        if override:
            return override

        # Level 4: Process tree — fallback for legacy hooks that predate the source flag.
        ptree_ide = _runtime._detect_ide_from_process_tree()
        if ptree_ide:
            return ptree_ide

        # Level 5: Self-reported payload fields.
        payload_client = _detect_payload_client_name(data, include_session_fallback=False)
        if payload_client:
            return payload_client

        # Level 6: Heuristic fallback — Claude-specific signals.
        if _runtime.getenv("CLAUDE_CODE_ENTRYPOINT"):
            return "claude"

        # Level 7: Copilot (session_id without other indicators).
        if data.get("session_id"):
            return "copilot"

        # Default to cursor (most common case)
        return "cursor"


    def _session_path(self, session_key: str) -> str:
        _runtime = self
        safe_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", session_key)
        return os.path.join(_runtime._SESSION_DIR, f"{safe_key}.json")


    def _closed_session_path(self, session_key, ide):
        # Policy isolation follows the active session directory; native IDs are
        # hashed so unusual provider identifiers cannot become filesystem paths.
        _runtime = self
        key = _hash_text(json.dumps([ide, session_key], separators=(',', ':')))
        return os.path.join(os.path.dirname(_runtime._SESSION_DIR), 'closed', key + '.json')


    def _closed_root_identity(self, context):
        _runtime = self
        return {key: context[key] for key in (
            'session_id', 'session_span_id', 'trace_id', 'trace_flags', 'tracestate',
            'root_agent_id', 'root_agent_id_source', 'conversation_id', 'ide',
            'agent_engine', 'agent_engine_confirmed', 'execution_epoch',
            'start_time_ns', 'end_time_ns',
            'cursor_subagent', 'cursor_subagent_link_only',
        ) if key in context}


    def _load_closed_session(self, session_key, ide):
        _runtime = self
        path = _runtime._closed_session_path(session_key, ide)
        try:
            ttl = _runtime._state_ttl_seconds()
            if ttl > 0 and _runtime.clock.time() - os.path.getmtime(path) > ttl:
                return None
            with open(path, encoding='utf-8') as stream:
                context = json.load(stream)
            if (isinstance(context, dict) and context.get('ide') == ide
                    and ProviderEventAdapter._native_trace_id(context.get('trace_id'))
                    and ProviderEventAdapter._native_span_id(context.get('session_span_id'))
                    and type(context.get('execution_epoch', 0)) is int and context.get('execution_epoch', 0) >= 0
                    and type(context.get('start_time_ns')) is int and context['start_time_ns'] > 0):
                return context
            return None
        except (OSError, ValueError, TypeError, RecursionError):
            return None


    def _remember_closed_session(self, session_key, context):
        _runtime = self
        ide = context.get('ide', 'unknown')
        prior = _runtime._load_closed_session(session_key, ide)
        def order(ctx):
            return (ctx.get('execution_epoch', 0), ctx.get('start_time_ns', 0))
        if not prior or order(context) >= order(prior):
            _runtime._atomic_write_json(_runtime._closed_session_path(session_key, ide), _runtime._closed_root_identity(context))


    def _queue_closed_session_observation(self, session_key, ide, context, event, data):
        _runtime = self
        record = {'context': _runtime._closed_root_identity(context), 'session_id': session_key,
                  'ide': ide, 'event': event, 'data': data, 'span_id': new_span_id(),
                  'timestamp_ns': data['_hook_event_time_ns']}
        path = os.path.join(os.path.dirname(_runtime._SESSION_DIR), 'closed-events', record['span_id'] + '.json')
        _runtime._atomic_write_json(path, record)


    def _queue_standalone_observation(self, ide, event, data):
        """Persist a callback without assigning a session or inferred parent."""
        _runtime = self
        upstream = _runtime._resolve_upstream_trace_context(data)
        context = {'trace_id': upstream['trace_id'] if upstream else _runtime.new_uuid().hex}
        if upstream:
            context.update(upstream_parent_span_id=upstream['parent_span_id'],
                           trace_flags=upstream.get('trace_flags', '01'))
            if upstream.get('tracestate'):
                context['tracestate'] = upstream['tracestate']
        frozen = _runtime.models.freeze(data)
        frozen['_hook_model_exported'] = True
        record = {'kind': 'standalone', 'context': context, 'ide': ide,
                  'event': event, 'data': frozen, 'span_id': new_span_id(),
                  'timestamp_ns': data['_hook_event_time_ns']}
        path = os.path.join(os.path.dirname(_runtime._SESSION_DIR), 'closed-events', record['span_id'] + '.json')
        _runtime._atomic_write_json(path, record)


    def _prepare_session_observation(self, session_key, ide, event, data, initial_context):
        """Select a terminal's execution before a concurrent new start can own it."""
        _runtime = self
        with _runtime._acquire_lock(_runtime._session_lock_path(session_key)):
            latest = _runtime._load_session_context(session_key)
            closed = _runtime._load_closed_session(session_key, ide)
            target = None
            if event in _SESSION_END_EVENTS:
                if (initial_context and initial_context.get('ide') == ide and latest
                        and _runtime._execution_owner(initial_context) != _runtime._execution_owner(latest)):
                    target = initial_context
                elif latest is None:
                    target = closed
                elif (closed and data['_hook_event_time_ns'] < latest.get('start_time_ns', 0)
                      and data['_hook_event_time_ns'] >= closed.get('start_time_ns', 0)):
                    target = closed
            if target:
                _runtime._queue_closed_session_observation(session_key, ide, target, event, data)
                return target, True
            if latest is None:
                latest = _runtime._new_session_context(data, ide)
                latest['session_id'] = session_key
                if closed:
                    latest['execution_epoch'] = closed.get('execution_epoch', 0) + 1
                _runtime._atomic_write_json(_runtime._session_path(session_key), latest)
            return latest, False


    def _new_session_context(self, data: dict, ide: str) -> dict:
        """Build a new session context without writing it."""
        _runtime = self
        upstream_ctx = _runtime._resolve_upstream_trace_context(data)
        ctx = {
            "session_span_id": new_span_id(),
            "phantom_parent_id": f"{random.getrandbits(64):016x}",
            "trace_id": f"{random.getrandbits(128):032x}",
            "start_time_ns": data.get("_hook_event_time_ns") or data.get("_hook_observed_time_ns") or _runtime.clock.time_ns(),
            "ide": ide,
            "generation_count": 0,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "context_origin": "synthetic",
            "root_agent_id": data.get("agent_id") or f"hook:{_runtime.new_uuid()}",
            "root_agent_id_source": "provider" if data.get("agent_id") else "hook",
        }
        if upstream_ctx is not None:
            ctx["trace_id"] = upstream_ctx["trace_id"]
            ctx["upstream_parent_span_id"] = upstream_ctx["parent_span_id"]
            ctx["trace_flags"] = upstream_ctx.get("trace_flags", "01")
            if upstream_ctx.get("tracestate"):
                ctx["tracestate"] = upstream_ctx["tracestate"]
            ctx["context_origin"] = "upstream"
        _runtime.models.remember(ctx, data)
        if isinstance(data.get('conversation_id'), str) and data['conversation_id']:
            ctx['conversation_id'] = data['conversation_id']

        repository_context = _runtime._resolve_repository_context(data)
        ctx.update(repository_context)
        ctx["repository_context_resolved"] = bool(repository_context.get("repo_root"))

        agent_engine = _resolved_agent_engine(data, ide=ide)
        if agent_engine and agent_engine != ide:
            ctx["agent_engine"] = agent_engine
            ctx["agent_engine_confirmed"] = True
        return ctx


    def _session_lock_path(self, session_key: str) -> str:
        _runtime = self
        safe_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", session_key)
        return os.path.join(_runtime._LOCK_DIR, f"{safe_key}.lock")


    def _create_session_context(self, session_key: str, data: dict, ide: str) -> dict:
        """Idempotently create and persist a session context."""
        _runtime = self
        os.makedirs(_runtime._SESSION_DIR, exist_ok=True)
        lock_path = _runtime._session_lock_path(session_key)
        with _runtime._acquire_lock(lock_path):
            existing = _runtime._load_session_context(session_key)
            if existing:
                return existing
            ctx = _runtime._new_session_context(data, ide)
            ctx["session_id"] = session_key
            _runtime._atomic_write_json(_runtime._session_path(session_key), ctx)
        return ctx


    def _load_session_context(self, session_key: Optional[str]) -> Optional[dict]:
        _runtime = self
        if not session_key:
            return None
        path = _runtime._session_path(session_key)
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh) or None
        except (OSError, json.JSONDecodeError):
            return None


    def _write_session_context(self, session_key: str, ctx: dict) -> None:
        _runtime = self
        os.makedirs(_runtime._SESSION_DIR, exist_ok=True)
        lock_path = _runtime._session_lock_path(session_key)
        with _runtime._acquire_lock(lock_path):
            _runtime._atomic_write_json(_runtime._session_path(session_key), ctx)


    def _update_session_context(self, session_key: str, mutator):
        """Atomically reload, mutate, and persist one session record."""
        _runtime = self
        os.makedirs(_runtime._SESSION_DIR, exist_ok=True)
        with _runtime._acquire_lock(_runtime._session_lock_path(session_key)):
            ctx = _runtime._load_session_context(session_key)
            if not ctx:
                return None, None
            result = mutator(ctx)
            _runtime._atomic_write_json(_runtime._session_path(session_key), ctx)
            return ctx, result


    def _maybe_enrich_session_context(self, session_key: Optional[str], session_ctx: Optional[dict], data: dict) -> Optional[dict]:
        _runtime = self
        if not session_key or not session_ctx:
            return session_ctx

        def mutate(latest: dict) -> None:
            if _runtime._execution_owner(latest) != _runtime._execution_owner(session_ctx):
                return
            repo_ctx = _runtime._resolve_repository_context(data, session_ctx=latest)
            for key in (
                "repo_root",
                "workspace_path",
                "vcs.repository.owner",
                "vcs.repository.name",
                "vcs.ref.head.name",
                "vcs.ref.head.type",
                "o11y.client.repository.remote.sha256",
            ):
                value = repo_ctx.get(key)
                if value:
                    latest[key] = value
            if repo_ctx.get("repo_root"):
                latest["repository_context_resolved"] = True
            repo_root = latest.get("repo_root")
            if repo_root and isinstance(latest.get("memory"), dict):
                normalize_memory_summary(latest["memory"], repo_root=repo_root)

        latest, _result = _runtime._update_session_context(session_key, mutate)
        return latest if latest and _runtime._execution_owner(latest) == _runtime._execution_owner(session_ctx) else session_ctx


    def _maybe_bind_session_to_upstream_context(self, session_key: Optional[str], session_ctx: Optional[dict], data: dict) -> Optional[dict]:
        _runtime = self
        if not session_key or not session_ctx or (session_ctx.get("context_origin") == "upstream" or session_ctx.get("identity_committed")):
            return session_ctx
        upstream_ctx = _runtime._resolve_upstream_trace_context(data)
        if upstream_ctx is None:
            return session_ctx

        def mutate(latest: dict) -> None:
            if _runtime._execution_owner(latest) != _runtime._execution_owner(session_ctx):
                return
            if latest.get("context_origin") == "upstream" or latest.get("identity_committed"):
                return
            latest["trace_id"] = upstream_ctx["trace_id"]
            latest["upstream_parent_span_id"] = upstream_ctx["parent_span_id"]
            latest["trace_flags"] = upstream_ctx.get("trace_flags", "01")
            if upstream_ctx.get("tracestate"):
                latest["tracestate"] = upstream_ctx["tracestate"]
            else:
                latest.pop("tracestate", None)
            latest["context_origin"] = "upstream"

        latest, _result = _runtime._update_session_context(session_key, mutate)
        return latest if latest and _runtime._execution_owner(latest) == _runtime._execution_owner(session_ctx) else session_ctx


    def _cursor_subagent_bindings(self):
        _runtime = self
        return CursorSubagentBindings(os.path.join(os.path.dirname(_runtime._SESSION_DIR), 'cursor-subagents'),
                                      ttl_seconds=_runtime._state_ttl_seconds())


    def _apply_cursor_subagent_binding(self, session_key, session_ctx):
        """Adopt exact native delegation before export; preserve committed traces."""
        _runtime = self
        if not session_ctx or session_ctx.get('ide') != 'cursor':
            return session_ctx
        with _runtime._acquire_lock(os.path.join(_runtime._LOCK_DIR, 'cursor-subagents.lock')):
            bindings = _runtime._cursor_subagent_bindings()
            binding = bindings.read(session_key, _runtime.clock.time_ns())
            if not binding:
                return session_ctx

            def bind(latest):
                if (_runtime._execution_owner(latest) != _runtime._execution_owner(session_ctx)
                        or latest.get('session_id') != session_key or latest.get('ide') != 'cursor'):
                    return
                if latest.get('root_export_file') and not latest.get('cursor_subagent'):
                    return  # An already attempted root keeps its name and ancestry.
                if not bindings.claim_child(session_key, latest['session_span_id'],
                                            latest.get('execution_epoch', 0), _runtime.clock.time_ns()):
                    return
                latest['cursor_subagent'] = binding
                same_parent = (latest.get('trace_id') == binding['parent_trace_id']
                               and latest.get('upstream_parent_span_id') == binding['parent_span_id'])
                adopt_context = not latest.get('identity_committed') and latest.get('context_origin') != 'upstream'
                if same_parent:
                    latest['cursor_subagent_link_only'] = False
                elif not adopt_context:
                    latest['cursor_subagent_link_only'] = True
                else:
                    latest['trace_id'] = binding['parent_trace_id']
                    latest['upstream_parent_span_id'] = binding['parent_span_id']
                    latest['context_origin'] = 'native_subagent_result'
                    if latest.get('root_agent_id_source') != 'provider':
                        latest['root_agent_id'] = session_key
                        latest['root_agent_id_source'] = 'provider'
                    latest['cursor_subagent_link_only'] = False
                if adopt_context:
                    latest['trace_flags'] = binding.get('parent_trace_flags', '01')
                    if binding.get('parent_tracestate'):
                        latest['tracestate'] = binding['parent_tracestate']
                    else:
                        latest.pop('tracestate', None)

            current, _ = _runtime._update_session_context(session_key, bind)
        return current if current and _runtime._execution_owner(current) == _runtime._execution_owner(session_ctx) else session_ctx


    def _register_cursor_subagent_result(self, session_ctx, data, span):
        """Persist the native child relationship independently of its parent's ACK."""
        _runtime = self
        if (not session_ctx or session_ctx.get('ide') != 'cursor' or data.get('tool_name') != 'Subagent'
                or not isinstance(data.get('_hook_cursor_child_result'), dict)):
            return
        context = span.get_span_context()
        if not context or not context.is_valid:
            return
        trace_id, span_id = f'{context.trace_id:032x}', f'{context.span_id:016x}'
        trace_flags = f'{int(context.trace_flags):02x}'
        tracestate = _runtime._CAPTURE_POLICY.redact({'tracestate': context.trace_state.to_header()}).get('tracestate', '')
        owner = session_ctx.get('session_id')
        invocation_id = data.get('tool_use_id')
        latest = _runtime._load_session_context(owner) if owner else None
        if (not latest or latest.get('ide') != 'cursor' or latest.get('session_id') != owner
                or _runtime._execution_owner(latest) != _runtime._execution_owner(session_ctx) or latest.get('trace_id') != trace_id):
            return
        invocations = [item for item in latest.get('tool_invocations', [])
                       if item.get('provider') == 'cursor' and item.get('tool_name') == 'Subagent'
                       and item.get('tool_use_id') == invocation_id
                       and item.get('agent_id') == (data.get('agent_id') or data.get('subagent_id'))]
        if len(invocations) != 1:
            return
        result = invocations[0].get('cursor_child_result')
        if not isinstance(result, dict) or result.get('session_id') != data['_hook_cursor_child_result'].get('session_id'):
            return
        record = {'child_session_id': result['session_id'], 'parent_session_id': owner,
                  'parent_session_span_id': latest['session_span_id'],
                  'parent_execution_epoch': latest.get('execution_epoch', 0),
                  'parent_trace_id': trace_id, 'parent_span_id': span_id,
                  'parent_trace_flags': trace_flags, 'parent_tracestate': tracestate,
                  'observed_at_ns': result['observed_at_ns'],
                  'completed_at_ns': result['completed_at_ns']
                  if result.get('status') == 'success' and result.get('background') is False else None,
                  'background': result['background'], 'status': result['status']}
        with _runtime._acquire_lock(os.path.join(_runtime._LOCK_DIR, 'cursor-subagents.lock')):
            registered = _runtime._cursor_subagent_bindings().register(record, _runtime.clock.time_ns())
        if registered:
            _runtime._apply_cursor_subagent_binding(result['session_id'], _runtime._load_session_context(result['session_id']))


    def _finalize_cursor_subagents(self, tracer, session_key, session_ctx, *, flush):
        """Close only children whose exact native launch result proves completion."""
        _runtime = self
        if (session_ctx or {}).get('ide') != 'cursor':
            return True
        for invocation in session_ctx.get('tool_invocations', []):
            result = invocation.get('cursor_child_result')
            if not isinstance(result, dict) or invocation.get('cursor_child_delivered'):
                continue
            child_key = result.get('session_id')
            with _runtime._acquire_lock(os.path.join(_runtime._LOCK_DIR, 'cursor-subagents.lock')):
                binding = _runtime._cursor_subagent_bindings().read(child_key, _runtime.clock.time_ns())
            if (not binding or binding['parent_session_id'] != session_key
                    or binding['parent_session_span_id'] != session_ctx.get('session_span_id')
                    or binding['parent_execution_epoch'] != session_ctx.get('execution_epoch', 0)):
                continue
            completed = binding.get('completed_at_ns')
            if completed is None or binding.get('background'):
                continue
            child = _runtime._apply_cursor_subagent_binding(child_key, _runtime._load_session_context(child_key))
            if (not child or child.get('ide') != 'cursor' or child.get('session_id') != child_key
                    or not isinstance(child.get('cursor_subagent'), dict)
                    or child['cursor_subagent'].get('child_session_id') != child_key
                    or child['cursor_subagent'].get('parent_session_span_id') != session_ctx.get('session_span_id')):
                continue
            if child.get('last_event_time_ns', child.get('start_time_ns', 0)) > completed:
                continue  # Later native work requires its own terminal or idle maintenance.

            def close(latest):
                if _runtime._execution_owner(latest) == _runtime._execution_owner(child):
                    latest.setdefault('end_time_ns', completed)
                    latest.setdefault('end_reason', 'native_tool_result')

            current, _ = _runtime._update_session_context(child_key, close)
            if current and _runtime._execution_owner(current) == _runtime._execution_owner(child):
                if not _runtime._finalize_session(tracer, child_key, current, 'cursor', flush=flush):
                    return False

                def delivered(latest):
                    if _runtime._execution_owner(latest) == _runtime._execution_owner(session_ctx):
                        for item in latest.get('tool_invocations', []):
                            if (item.get('provider') == 'cursor' and item.get('tool_use_id') == invocation.get('tool_use_id')
                                    and item.get('agent_id') == invocation.get('agent_id')
                                    and item.get('generation_key') == invocation.get('generation_key')
                                    and (item.get('cursor_child_result') or {}).get('session_id') == child_key):
                                item['cursor_child_delivered'] = True

                _runtime._update_session_context(session_key, delivered)
        return True


    def _clear_session_context(self, session_key: Optional[str]) -> None:
        _runtime = self
        if not session_key:
            return
        try:
            path = _runtime._session_path(session_key)
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass


    def _remember_pending_generation(self, session_ctx: dict, gen_key: str, *, make_current: bool = True) -> str:
        _runtime = self
        pending = session_ctx.setdefault("pending_generations", [])
        if gen_key not in pending:
            pending.append(gen_key)
            session_ctx["generation_count"] = session_ctx.get("generation_count", 0) + 1
        if make_current:
            session_ctx["current_generation"] = gen_key
        return gen_key


    def _new_generation_key(self, session_key: str, session_ctx: dict) -> str:
        _runtime = self
        count = session_ctx.get("generation_count", 0) + 1
        gen_key = f"{session_key}_gen_{count}"
        session_ctx["generation_count"] = count
        pending = session_ctx.setdefault("pending_generations", [])
        if gen_key not in pending:
            pending.append(gen_key)
        session_ctx["current_generation"] = gen_key
        return gen_key


    def _resolve_generation_key(self, data: dict, session_ctx: Optional[dict]) -> Optional[str]:
        """Resolve the generation key for this event.

        Cursor provides generation_id directly. Copilot derives it from the
        session context's current_generation counter.
        """
        _runtime = self
        gen_id = _generation_key_from_data(data)
        if gen_id:
            return gen_id
        if session_ctx:
            return session_ctx.get("current_generation")
        return None


    def _batch_enabled(self) -> bool:
        _runtime = self
        return _safe_bool(_runtime.getenv("IDE_OTEL_BATCH_ON_STOP", ""))


    def _local_spans_configured(self) -> bool:
        _runtime = self
        return bool(_runtime.getenv("IDE_OTEL_LOCAL_SPANS", "") or _runtime.getenv("IDE_OTEL_LOCAL_TRACE_SAVING", ""))


    def _local_spans_enabled(self) -> bool:
        """Return whether local spans are enabled for the current session."""
        _runtime = self
        if _runtime._local_spans_configured():
            val = _runtime.getenv("IDE_OTEL_LOCAL_SPANS", "") or _runtime.getenv("IDE_OTEL_LOCAL_TRACE_SAVING", "")
            return _safe_bool(val)
        return _runtime._batch_enabled()


    def _continue_response_json(self) -> str:
        _runtime = self
        payload = {"continue": True}
        if _runtime._local_spans_configured():
            payload["local_spans"] = _runtime._local_spans_enabled()
        return json.dumps(payload)


    def _response_adapter_for(self, ide: str) -> HookResponseAdapter:
        _runtime = self
        return _runtime._HOOK_RESPONSE_ADAPTERS.get(ide, _runtime._DEFAULT_HOOK_RESPONSE_ADAPTER)


    def _stdout_response(self,
        event_name: str,
        ide: str,
        data: dict,
        governance: Optional[GovernanceResponse] = None,
    ) -> Optional[str]:
        _runtime = self
        payload = _runtime._response_adapter_for(ide).build_payload(event_name, data, governance)
        if payload is None:
            return None
        return json.dumps(payload)


    def _emit_stdout_response(self,
        event_name: str,
        ide: str,
        data: dict,
        governance: Optional[GovernanceResponse] = None,
    ) -> None:
        _runtime = self
        response = _runtime._stdout_response(event_name, ide, data, governance)
        if response is not None:
            print(response)


    def _local_span_path(self, session_key: Optional[str]) -> str:
        _runtime = self
        key = session_key or "unscoped"
        safe_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", key)
        return os.path.join(_runtime._LOCAL_SPANS_DIR, f"{safe_key}.jsonl")


    def _batch_path(self, key: str) -> str:
        _runtime = self
        safe_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", key)
        return os.path.join(_runtime._BATCH_DIR, f"{safe_key}.jsonl")


    def _batch_lock_path(self, key: str) -> str:
        # Native generation IDs may equal their session ID. Keep their append/ack
        # locks in a separate domain from the owning session context lock.
        _runtime = self
        safe_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", key)
        return os.path.join(_runtime._LOCK_DIR, "batches", f"{safe_key}.lock")


    def _append_batch_event(self, key: str, event_name: str, data: dict) -> None:
        _runtime = self
        os.makedirs(_runtime._BATCH_DIR, exist_ok=True)
        observed = data.get('_hook_observed_time_ns') or _runtime.clock.time_ns()
        record = {"event": event_name, "timestamp_ns": data.get('_hook_event_time_ns') or observed,
                  "observed_time_ns": observed, "span_id": new_span_id(), "data": data}
        with _runtime._acquire_lock(_runtime._batch_lock_path(key)):
            with open(_runtime._batch_path(key), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=True) + "\n")


    def _batch_record_key(self, record):
        _runtime = self
        if record.get('span_id'):
            return record['span_id']
        return _hash_text(json.dumps(record, sort_keys=True))


    def _ack_batch_snapshot(self, key, consumed, *, retire=False):
        """Never unlink callbacks appended after the loaded snapshot.

        With new observations, keep the snapshot for an at-least-once retry. When
        quarantining it, retire only those records and retain unattempted callbacks.
        No session lock is acquired while this file lock is held.
        """
        _runtime = self
        with _runtime._acquire_lock(_runtime._batch_lock_path(key)):
            current = _runtime._load_batch_events(key)
            remaining = [record for record in current if _runtime._batch_record_key(record) not in consumed]
            if remaining and not retire:
                return False
            if remaining:
                text = ''.join(json.dumps(record, ensure_ascii=True) + '\n' for record in remaining)
                path = _runtime._batch_path(key)
                temporary = path + '.ack.tmp'
                with open(temporary, 'w', encoding='utf-8') as fh:
                    fh.write(text)
                os.replace(temporary, path)
            else:
                _runtime._clear_batch_events(key)
            return not remaining


    def _snapshot_generation(self, gen_key, session_ctx):
        """Publish handoff ownership under the same lock used by callback append."""
        _runtime = self
        def snapshot(latest):
            batch = sorted(_runtime._load_batch_events(gen_key), key=lambda entry: entry.get('timestamp_ns') or 0)
            if batch:
                latest.setdefault('batch_handoffs', {}).setdefault(gen_key, {'installed': False, 'pending': []})
            return batch
        owner = (session_ctx or {}).get('session_id')
        if owner:
            current, batch = _runtime._update_session_context(owner, snapshot)
            if current is not None:
                session_ctx.update(current)
                return batch
        return sorted(_runtime._load_batch_events(gen_key), key=lambda entry: entry.get('timestamp_ns') or 0)


    def _active_agent_generation(self, state, event, data):
        _runtime = self
        agent = data.get('parent_agent_id') if event == 'SubagentStart' else data.get('agent_id') or data.get('subagent_id')
        return next((item.get('generation_key') for item in state.get('agent_invocations', [])
                     if agent and item.get('agent_id') == agent and item.get('state') == 'open'), None)


    def _batch_generation_owner(self, state, event, data):
        _runtime = self
        scope = batch_delivery_scope(state, event, data)
        if scope:
            return scope.get('generation_key')
        agent = data.get('parent_agent_id') if event == 'SubagentStart' else data.get('agent_id') or data.get('subagent_id')
        handoffs = state.get('batch_handoffs', {})
        return next((invocation.get('generation_key') for invocation in reversed(state.get('agent_invocations', []))
                     if agent and invocation.get('agent_id') == agent and invocation.get('generation_key') in handoffs), None)


    def _install_batch_handoff(self, state, gen_key, deferred, now, identity):
        _runtime = self
        defer_batch_scopes(state, gen_key, deferred, now)
        handoff = state.setdefault('batch_handoffs', {}).setdefault(gen_key, {})
        handoff.update(installed=True, span_id=identity['span_id'], trace_id=identity['trace_id'])
        for record in handoff.pop('pending', []):
            plan_streaming(state, record['event'], record['data'], gen_key)


    def _load_batch_events(self, key: str) -> list:
        _runtime = self
        path = _runtime._batch_path(key)
        if not os.path.exists(path):
            return []
        events = []
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        try:
                            events.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
        except OSError:
            pass
        return events


    def _clear_batch_events(self, key: str) -> None:
        _runtime = self
        try:
            path = _runtime._batch_path(key)
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass


    def _defer_finalizing_callback(self, session_key, session_ctx, event_name, data):
        _runtime = self
        if not session_ctx.get('finalizing'):
            return None
        # A callback without evidence of a new execution is still an observation.
        # Keep it on the old root's journal rather than labeling it a duplicate or
        # mutating an already attempted generation's identities and timestamps.
        _runtime._append_batch_event(f'{session_key}_session', event_name, data)
        session_ctx['observation_revision'] = session_ctx.get('observation_revision', 0) + 1
        return BufferedEventDecision(None, {**data, '_hook_deferred_callback': True})


    def _update_callback_context(self, session_key, event_name, data, ide, expected_context, mutate):
        """Keep a delayed observation on the execution that originally owned it."""
        _runtime = self
        def retired():
            _runtime._queue_closed_session_observation(session_key, ide, expected_context, event_name, data)
            return BufferedEventDecision(None, {**data, '_hook_closed_observation': True})

        def guarded(latest):
            if expected_context and _runtime._execution_owner(latest) != _runtime._execution_owner(expected_context):
                return retired()
            return mutate(latest)

        context, decision = _runtime._update_session_context(session_key, guarded)
        if context is None and expected_context:
            # The old root may already be accepted and removed. Its captured IDs
            # still own this observation; never recreate a root or use a successor.
            return expected_context, retired()
        return context, decision


    def _buffer_session_event(self, session_key: str, event_name: str, data: dict, ide: str,
                              *, expected_context=None) -> BufferedEventDecision:
        """Atomically prepare and append a generation-owned event."""
        _runtime = self
        now_ns = _runtime.clock.time_ns()

        def mutate(session_ctx: dict) -> BufferedEventDecision:
            deferred = _runtime._defer_finalizing_callback(session_key, session_ctx, event_name, data)
            if deferred:
                return deferred
            prepared = correlate_native_subagent_launch(
                session_ctx, ide, event_name, data, now_ns, ttl_seconds=_runtime._state_ttl_seconds(),
            )
            return prepare(session_ctx, prepared)

        def prepare(session_ctx: dict, data: dict) -> BufferedEventDecision:
            explicit_gen = _generation_key_from_data(data)
            launch_generation = data.get('_hook_launch_generation_key')
            branch_generation = _runtime._active_agent_generation(session_ctx, event_name, data)
            if branch_generation and event_name != 'SubagentStart':
                data['_hook_agent_branch'] = True
            async_generation = _runtime._batch_generation_owner(session_ctx, event_name, data)
            if async_generation or launch_generation or branch_generation:
                gen_key = async_generation or launch_generation or branch_generation
            elif event_name in _GENERATION_START_EVENTS:
                event_id = data.get("_hook_event_id")
                if (
                    session_ctx.get("current_generation")
                    and event_id
                    and session_ctx.get("active_prompt_event_id") == event_id
                ):
                    return BufferedEventDecision(
                        session_ctx.get("current_generation"),
                        data,
                        duplicate=True,
                    )
                gen_key = (
                    _runtime._remember_pending_generation(session_ctx, explicit_gen)
                    if explicit_gen
                    else _runtime._new_generation_key(session_key, session_ctx)
                )
                session_ctx["active_prompt_event_id"] = event_id
            elif explicit_gen:
                gen_key = _runtime._remember_pending_generation(session_ctx, explicit_gen)
            else:
                gen_key = session_ctx.get("current_generation")
                # Correlation may supply an omitted agent ID. Resolve that before
                # creating another root generation for a late terminal callback.
                if not gen_key and event_name != 'SubagentStop':
                    gen_key = _runtime._new_generation_key(session_key, session_ctx)

            decision = ToolInvocationCorrelator(
                session_ctx, ide, gen_key, now_ns,
                ttl_seconds=_runtime._state_ttl_seconds(), capture_content=_runtime._CAPTURE_POLICY.content_enabled,
            ).prepare(
                event_name,
                data,
            )
            async_generation = _runtime._batch_generation_owner(session_ctx, event_name, decision.data) or async_generation
            gen_key = async_generation or gen_key
            if not gen_key:
                gen_key = _runtime._new_generation_key(session_key, session_ctx)
            decision.generation_key = gen_key
            handoff = session_ctx.get('batch_handoffs', {}).get(gen_key)
            if not decision.duplicate:
                if decision.correlated:
                    decision.data["_mcp_correlated_evidence"] = True
                if not async_generation and handoff is None:
                    _runtime._append_batch_event(gen_key, event_name, decision.data)
            if async_generation or handoff is not None:
                if not decision.duplicate:
                    if handoff is not None and not handoff.get('installed'):
                        handoff.setdefault('pending', []).append({'event': event_name, 'data': decision.data})
                    else:
                        plan_streaming(session_ctx, event_name, decision.data, gen_key)
                decision.data['_batch_async_scope'] = True
                decision.data['_replay_only'] = True
            session_ctx["last_seen_at_ns"] = now_ns
            return decision

        _ctx, decision = _runtime._update_callback_context(session_key, event_name, data, ide, expected_context, mutate)
        if decision is None:
            session_ctx = _runtime._create_session_context(session_key, data, ide)
            _ctx, decision = _runtime._update_session_context(session_key, mutate)
            if decision is None:
                gen_key = _runtime._resolve_generation_key(data, session_ctx)
                return BufferedEventDecision(gen_key, data)
        return decision


    def _buffer_generation_end(self, session_key: str, event_name: str, data: dict, ide: str,
                               *, expected_context=None) -> BufferedEventDecision:
        """Append a terminal callback, creating an incomplete generation if needed."""
        _runtime = self
        now_ns = _runtime.clock.time_ns()

        def mutate(session_ctx: dict) -> BufferedEventDecision:
            deferred = _runtime._defer_finalizing_callback(session_key, session_ctx, event_name, data)
            if deferred:
                return deferred
            gen_key = _generation_key_from_data(data) or session_ctx.get("current_generation")
            if not gen_key:
                pending = session_ctx.get("pending_generations") or []
                gen_key = pending[-1] if pending else None
            if not gen_key:
                gen_key = _runtime._new_generation_key(session_key, session_ctx)
            decision = ToolInvocationCorrelator(
                session_ctx, ide, gen_key, now_ns,
                ttl_seconds=_runtime._state_ttl_seconds(), capture_content=_runtime._CAPTURE_POLICY.content_enabled,
            ).prepare(
                event_name,
                data,
            )
            if not decision.duplicate:
                _runtime._append_batch_event(gen_key, event_name, decision.data)
            session_ctx["last_seen_at_ns"] = now_ns
            return decision

        _ctx, decision = _runtime._update_callback_context(session_key, event_name, data, ide, expected_context, mutate)
        return decision or BufferedEventDecision(None, data)


    def _journal_session_end(self, session_key, event_name, data, *, session_ctx=None, ide=None):
        _runtime = self
        def journal(latest):
            if session_ctx and _runtime._execution_owner(latest) != _runtime._execution_owner(session_ctx):
                _runtime._queue_closed_session_observation(session_key, ide, session_ctx, event_name, data)
                return False
            key = f'{session_key}_session'
            existing = next((entry for entry in _runtime._load_batch_events(key)
                             if entry.get('data', {}).get('_hook_event_id') == data.get('_hook_event_id')), None)
            if existing is None:
                _runtime._append_batch_event(key, event_name, data)
                latest['observation_revision'] = latest.get('observation_revision', 0) + 1
            latest.setdefault('end_time_ns', data['_hook_event_time_ns'])
            latest.setdefault('end_reason', 'session_end')
            return True
        latest, journaled = _runtime._update_session_context(session_key, journal)
        if latest is None and session_ctx:
            with _runtime._acquire_lock(_runtime._session_lock_path(session_key)):
                _runtime._queue_closed_session_observation(session_key, ide, session_ctx, event_name, data)
            return False
        return journaled


    def _prepare_streaming_session_event(self,
        session_key: str,
        event_name: str,
        data: dict,
        ide: str,
        *, expected_context=None,
    ) -> BufferedEventDecision:
        """Apply the same persisted dedupe/correlation policy without writing a batch."""
        _runtime = self
        now_ns = _runtime.clock.time_ns()

        def mutate(session_ctx: dict) -> BufferedEventDecision:
            deferred = _runtime._defer_finalizing_callback(session_key, session_ctx, event_name, data)
            if deferred:
                return deferred
            prepared = correlate_native_subagent_launch(
                session_ctx, ide, event_name, data, now_ns, ttl_seconds=_runtime._state_ttl_seconds(),
            )
            return prepare(session_ctx, prepared)

        def prepare(session_ctx: dict, data: dict) -> BufferedEventDecision:
            explicit_gen = _generation_key_from_data(data)
            launch_generation = data.get('_hook_launch_generation_key')
            branch_generation = _runtime._active_agent_generation(session_ctx, event_name, data)
            if branch_generation and event_name != 'SubagentStart':
                data['_hook_agent_branch'] = True
            async_scope = active_agent_scope(session_ctx, event_name, data)
            if async_scope or launch_generation or branch_generation:
                gen_key = async_scope['generation_key'] if async_scope else launch_generation or branch_generation
            elif event_name in _GENERATION_START_EVENTS:
                event_id = data.get("_hook_event_id")
                if (
                    session_ctx.get("current_generation")
                    and event_id
                    and session_ctx.get("active_prompt_event_id") == event_id
                ):
                    return BufferedEventDecision(
                        session_ctx.get("current_generation"),
                        data,
                        duplicate=True,
                    )
                gen_key = (
                    _runtime._remember_pending_generation(session_ctx, explicit_gen)
                    if explicit_gen
                    else _runtime._new_generation_key(session_key, session_ctx)
                )
                session_ctx["active_prompt_event_id"] = event_id
            elif event_name in _GENERATION_END_EVENTS:
                gen_key = explicit_gen or session_ctx.get("current_generation")
                if not gen_key:
                    gen_key = _runtime._new_generation_key(session_key, session_ctx)
            elif explicit_gen:
                gen_key = _runtime._remember_pending_generation(session_ctx, explicit_gen)
            else:
                gen_key = session_ctx.get("current_generation")
                if not gen_key:
                    gen_key = _runtime._new_generation_key(session_key, session_ctx)
            decision = ToolInvocationCorrelator(
                session_ctx, ide, gen_key, now_ns,
                ttl_seconds=_runtime._state_ttl_seconds(), capture_content=_runtime._CAPTURE_POLICY.content_enabled,
            ).prepare(
                event_name,
                data,
            )
            session_ctx["last_seen_at_ns"] = now_ns
            return decision

        _ctx, decision = _runtime._update_callback_context(session_key, event_name, data, ide, expected_context, mutate)
        return decision or BufferedEventDecision(None, data)


    def _emit_streaming_event(self, tracer, session_key, event_name, data, ide, generation_key, *, expected_execution=None):
        """Persist scope and callback identities before retryable SDK export."""
        _runtime = self
        data.setdefault('_hook_observed_time_ns', _runtime.clock.time_ns())

        def prepare(latest):
            if expected_execution is not None and _runtime._execution_signature(latest) != expected_execution:
                return None
            records = (list(latest.get('stream_outbox', [])) if data.get('_replay_only')
                       else plan_streaming(latest, event_name, data, generation_key))
            for record in records:
                if not record['data'].get('_hook_model_exported'):
                    record['data'] = _runtime.models.freeze(record['data'], latest)
                    record['data']['_hook_model_exported'] = True
            return records

        current, records = _runtime._update_session_context(session_key, prepare)
        if not current or records is None:
            return False
        for record in records:
            role = record.get('role', 'callback')
            parent = _runtime._make_trace_context(record['trace_id'], record['parent_span_id'],
                                         current.get('trace_flags', '01'), current.get('tracestate'))
            with export_identity(record['trace_id'], record['span_id']):
                span = tracer.start_span(record['name'], context=parent, start_time=record['start'],
                                         kind=_runtime.SpanKind.INTERNAL,
                                         attributes=_runtime._initial_span_attributes(role, record['event'], record['data'], session_ctx=current),
                                         links=_runtime._event_span_links(record['data'], current))
            span.set_attribute('o11y.timing.basis', record['basis'])
            span.set_attribute('o11y.timing.inferred', record['basis'] != 'matching_callback')
            if record.get('missing'):
                span.set_attribute('o11y.timing.missing_end', True)
            with _runtime._span_context(span):
                if record.get('scope_only'):
                    enrichment.populate_span(span, record['event'], record['data'], ide,
                                             session_ctx=current, capture_policy=_runtime._CAPTURE_POLICY, span_role=role)
                    _runtime._apply_operation_status(span, record['event'], record['data'])
                else:
                    _runtime._populate_span(span, record['event'], record['data'], ide, session_ctx=current, span_role=role)
                    _runtime._remember_agent_span_context(session_key, current, record['event'], record['data'], span)
            span.set_attribute('o11y.span.role', role)
            if role == 'generation' and record.get('generation_key'):
                span.set_attribute('o11y.client.generation_id', record['generation_key'])
            if record['end'] < record['start']:
                span.set_attribute('o11y.timing.end_before_start', True)
            span.end(end_time=record['end'])
            if role == 'tool':
                _runtime._register_cursor_subagent_result(current, record['data'], span)
        success = _runtime._force_flush_provider(authoritative_signal='traces')
        if success:
            exported = {record['span_id'] for record in records}
            _runtime._update_session_context(session_key, lambda latest: latest.__setitem__(
                'stream_outbox', [r for r in latest.get('stream_outbox', []) if r['span_id'] not in exported]))
        else:
            def failed(latest):
                retained = []
                attempted = {record['span_id'] for record in records}
                for record in latest.get('stream_outbox', []):
                    if record['span_id'] in attempted:
                        record['attempts'] = record.get('attempts', 0) + 1
                    if record.get('attempts', 0) >= _runtime._CAPTURE_POLICY.max_export_attempts:
                        _runtime._atomic_write_json(os.path.join(_runtime._BATCH_DIR, record['span_id'] + '.quarantine.json'), {
                            'record': record, 'trace_id': latest['trace_id'],
                            'policy_id': _runtime._CAPTURE_POLICY.fingerprint, 'reason': 'export_attempts_exhausted',
                        })
                        _runtime._LOGGER.error('Streaming export attempts exhausted; policy-filtered record quarantined')
                    else:
                        retained.append(record)
                latest['stream_outbox'] = retained
            _runtime._update_session_context(session_key, failed)
        return success


    def _complete_generation_state(self, session_key: str, gen_key: str, memory: Optional[dict] = None) -> None:
        _runtime = self
        def mutate(session_ctx: dict) -> None:
            session_ctx.get('batch_handoffs', {}).pop(gen_key, None)
            pending = session_ctx.get("pending_generations")
            if isinstance(pending, list):
                session_ctx["pending_generations"] = [key for key in pending if key != gen_key]
            if session_ctx.get("current_generation") == gen_key:
                session_ctx.pop("current_generation", None)
                session_ctx.pop("active_prompt_event_id", None)
            invocations = session_ctx.get("tool_invocations")
            if isinstance(invocations, list):
                session_ctx["tool_invocations"] = [
                    item for item in invocations if item.get("generation_key") != gen_key or item.get("state") == "open"
                    or item.get("spawned_agent_id") and not item.get("invoked_agent_id")
                    or item.get('cursor_child_result') and not item.get('cursor_child_delivered')
                ]
            agents = session_ctx.get("agent_invocations")
            if isinstance(agents, list):
                session_ctx["agent_invocations"] = [
                    item for item in agents if item.get("generation_key") != gen_key or item.get("state") == "open"
                ]
            seen = session_ctx.get("seen_events")
            if isinstance(seen, list):
                session_ctx["seen_events"] = [
                    item for item in seen if item.get("generation_key") != gen_key
                ]
            if isinstance(memory, dict):
                session_ctx["memory"] = memory

        _runtime._update_session_context(session_key, mutate)


    def _pending_batch_keys_for_session(self, session_key: str, session_ctx: Optional[dict]) -> list:
        """Enumerate registered and discovered generation batches owned by a session."""
        _runtime = self
        keys = []
        if session_ctx:
            for key in session_ctx.get("pending_generations") or []:
                if key and key not in keys:
                    keys.append(key)
            current = session_ctx.get("current_generation")
            if current and current not in keys:
                keys.append(current)

        if not os.path.isdir(_runtime._BATCH_DIR):
            return keys
        session_batch_key = f"{session_key}_session"
        for name in os.listdir(_runtime._BATCH_DIR):
            if not name.endswith(".jsonl"):
                continue
            key = name[:-6]
            if key == session_batch_key or key in keys:
                continue
            events = _runtime._load_batch_events(key)
            if any(_session_key(entry.get("data") or {}) == session_key for entry in events):
                keys.append(key)
        return keys


    def _parse_traceparent(self, value: Optional[str]) -> Optional[dict]:
        _runtime = self
        if not isinstance(value, str):
            return None
        parts = value.strip().lower().split("-")
        if len(parts) < 4:
            return None
        version, trace_id, span_id, trace_flags = parts[:4]
        if version == "ff":
            return None
        if len(version) != 2 or len(trace_flags) != 2:
            return None
        if version == "00" and len(parts) != 4:
            return None
        if version != "00" and len(parts) > 4 and any(part == "" for part in parts[4:]):
            return None
        if any(ch not in _HEX_DIGITS for ch in version) or any(ch not in _HEX_DIGITS for ch in trace_flags):
            return None
        if not _TRACE_ID_RE.match(trace_id) or not _SPAN_ID_RE.match(span_id):
            return None
        if trace_id == "0" * 32 or span_id == "0" * 16:
            return None
        return {
            "trace_id": trace_id,
            "parent_span_id": span_id,
            "trace_flags": trace_flags,
        }


    def _resolve_upstream_trace_context(self, data: Optional[dict]) -> Optional[dict]:
        _runtime = self
        data = data or {}
        tracestate = _first_present(data, ("tracestate",)) or _runtime._first_env(
            ("IDE_OTEL_TRACESTATE", "TRACESTATE", "OTEL_TRACESTATE")
        )
        traceparent = _first_present(data, ("traceparent",)) or _runtime._first_env(
            ("IDE_OTEL_TRACEPARENT", "TRACEPARENT", "OTEL_TRACEPARENT")
        )
        parsed = _runtime._parse_traceparent(traceparent)
        if parsed is not None:
            if isinstance(tracestate, str) and tracestate.strip():
                parsed["tracestate"] = tracestate.strip()
            return parsed

        trace_id = _lower_or_none(_first_present(data, ("trace_id",)) or _runtime._first_env(
            ("IDE_OTEL_TRACE_ID", "TRACE_ID", "OTEL_TRACE_ID")
        ))
        span_id = _lower_or_none(_first_present(data, ("span_id",)) or _runtime._first_env(
            ("IDE_OTEL_SPAN_ID", "SPAN_ID", "OTEL_SPAN_ID")
        ))
        parent_span_id = _lower_or_none(_first_present(data, ("parent_span_id",)) or _runtime._first_env(
            ("IDE_OTEL_PARENT_SPAN_ID", "PARENT_SPAN_ID", "OTEL_PARENT_SPAN_ID")
        ))
        trace_flags = _lower_or_none(_first_present(data, ("trace_flags",)) or _runtime._first_env(
            ("IDE_OTEL_TRACE_FLAGS", "TRACE_FLAGS", "OTEL_TRACE_FLAGS")
        )) or "01"
        effective_parent_span_id = span_id or parent_span_id
        if trace_id is None or effective_parent_span_id is None:
            return None
        if not _TRACE_ID_RE.match(trace_id) or trace_id == "0" * 32:
            return None
        if not _SPAN_ID_RE.match(effective_parent_span_id) or effective_parent_span_id == "0" * 16:
            return None
        if not re.fullmatch(r"[0-9a-f]{2}", trace_flags):
            trace_flags = "01"
        ctx = {
            "trace_id": trace_id,
            "parent_span_id": effective_parent_span_id,
            "trace_flags": trace_flags,
        }
        if isinstance(tracestate, str) and tracestate.strip():
            ctx["tracestate"] = tracestate.strip()
        return ctx


    def _make_trace_context(self,
        trace_id_hex: str,
        span_id_hex: str,
        trace_flags_hex: str = "01",
        tracestate_header: Optional[str] = None,
    ):
        """Create an OTel context from hex trace/span IDs for cross-process linking."""
        _runtime = self
        if _runtime.SpanContext is None:
            return None
        try:
            tid = int(trace_id_hex, 16)
            sid = int(span_id_hex, 16)
        except (ValueError, TypeError):
            return None
        if not tid or not sid:
            return None
        trace_flags = _runtime.TraceFlags(_runtime.TraceFlags.SAMPLED)
        try:
            trace_flags = _runtime.TraceFlags(int(trace_flags_hex, 16) & 0xFF)
        except (ValueError, TypeError):
            pass
        trace_state = _runtime.TraceState()
        if tracestate_header and hasattr(_runtime.TraceState, "from_header"):
            try:
                parsed_state = _runtime.TraceState.from_header([tracestate_header])
                if parsed_state is not None:
                    trace_state = parsed_state
            except Exception:
                pass
        ctx = _runtime.SpanContext(
            trace_id=tid, span_id=sid, is_remote=True,
            trace_flags=trace_flags, trace_state=trace_state,
        )
        return _runtime.trace.set_span_in_context(_runtime.NonRecordingSpan(ctx))


    def _session_trace_context(self, session_ctx: Optional[dict]):
        _runtime = self
        if not session_ctx:
            return None
        return _runtime._make_trace_context(
            session_ctx.get("trace_id", "0"),
            session_ctx.get("session_span_id") or session_ctx.get("upstream_parent_span_id") or session_ctx.get("phantom_parent_id", "0"),
            session_ctx.get("trace_flags", "01"),
            session_ctx.get("tracestate"),
        )


    def _event_parent_trace_context(self, data: dict, session_ctx: Optional[dict]):
        _runtime = self
        upstream_ctx = _runtime._resolve_upstream_trace_context(data)
        if upstream_ctx is not None:
            return _runtime._make_trace_context(
                upstream_ctx["trace_id"],
                upstream_ctx["parent_span_id"],
                upstream_ctx.get("trace_flags", "01"),
                upstream_ctx.get("tracestate"),
            )
        return _runtime._session_trace_context(session_ctx)


    def _native_span_links(self, data: dict) -> list:
        """Create a link to a validated native span without inventing identifiers."""
        _runtime = self
        if _runtime.SpanContext is None or _runtime.Link is None or _runtime.TraceFlags is None or _runtime.TraceState is None:
            return []
        trace_id = ProviderEventAdapter._native_trace_id(data.get("native_trace_id"))
        span_id = ProviderEventAdapter._native_span_id(
            data.get("native_span_id") or data.get("native_parent_span_id")
        )
        if not trace_id or not span_id:
            return []
        try:
            native_context = _runtime.SpanContext(
                trace_id=int(trace_id, 16),
                span_id=int(span_id, 16),
                is_remote=True,
                trace_flags=_runtime.TraceFlags(_runtime.TraceFlags.SAMPLED),
                trace_state=_runtime.TraceState(),
            )
            return [_runtime.Link(native_context, attributes={
                "o11y.client.native_source": (
                    data.get("native_source") or data.get("_hook_provider_adapter", "unknown")
                )
            })]
        except (TypeError, ValueError):
            return []


    def _agent_relationship_links(self, data: dict, session_ctx: Optional[dict]) -> list:
        _runtime = self
        if _runtime.SpanContext is None or _runtime.Link is None or _runtime.TraceFlags is None or _runtime.TraceState is None or not session_ctx:
            return []
        target_agent_id = None
        event_name = data.get("_canonical_event_name")
        if event_name == "SubagentStop":
            target_agent_id = data.get("agent_id")
        elif event_name == "SubagentStart":
            target_agent_id = data.get("parent_agent_id")
        if not target_agent_id:
            return []
        invocation = next(
            (
                item for item in session_ctx.get("agent_invocations", [])
                if item.get("agent_id") == target_agent_id
                and item.get("start_trace_id")
                and item.get("start_span_id")
            ),
            None,
        )
        if not invocation:
            return []
        try:
            context = _runtime.SpanContext(
                trace_id=int(invocation["start_trace_id"], 16),
                span_id=int(invocation["start_span_id"], 16),
                is_remote=True,
                trace_flags=_runtime.TraceFlags(int(invocation.get('start_trace_flags', '01'), 16)),
                trace_state=_runtime.TraceState.from_header([invocation['start_tracestate']])
                if invocation.get('start_tracestate') else _runtime.TraceState(),
            )
            return [_runtime.Link(context, attributes={"o11y.client.link.type": "delegation"})]
        except (TypeError, ValueError):
            return []


    def _event_span_links(self, data: dict, session_ctx: Optional[dict]) -> list:
        _runtime = self
        links = _runtime._native_span_links(data)
        links.extend(_runtime._agent_relationship_links(data, session_ctx))
        upstream = _runtime._resolve_upstream_trace_context(data)
        if upstream and session_ctx and session_ctx.get('identity_committed') and upstream['trace_id'] != session_ctx.get('trace_id'):
            if _runtime.SpanContext is not None and _runtime.Link is not None:
                context = _runtime.SpanContext(trace_id=int(upstream['trace_id'], 16), span_id=int(upstream['parent_span_id'], 16),
                                      is_remote=True, trace_flags=_runtime.TraceFlags(int(upstream.get('trace_flags', '01'), 16)),
                                      trace_state=_runtime.TraceState())
                links.append(_runtime.Link(context, attributes={'o11y.relationship': 'late_upstream'}))
        return links


    def _remember_agent_span_context(self,
        session_key: Optional[str],
        session_ctx: Optional[dict],
        event_name: str,
        data: dict,
        span,
    ) -> None:
        _runtime = self
        is_agent = event_name == 'SubagentStart' and data.get('agent_id')
        is_tool = event_name == 'PreToolUse' and data.get('tool_use_id')
        if not (is_agent or is_tool) or not session_key or not session_ctx:
            return
        collection, identity_key = ('agent_invocations', 'agent_id') if is_agent else ('tool_invocations', 'tool_use_id')
        try:
            context = span.get_span_context()
            if context is None or not context.is_valid:
                return
            trace_id = f"{context.trace_id:032x}"
            span_id = f"{context.span_id:016x}"
            trace_flags = f'{int(context.trace_flags):02x}'
            tracestate = _runtime._CAPTURE_POLICY.redact({'tracestate': context.trace_state.to_header()}).get('tracestate', '')
        except Exception:
            return

        def mutate(latest: dict) -> None:
            for invocation in reversed(latest.get(collection, [])):
                if invocation.get(identity_key) == data.get(identity_key):
                    invocation["start_trace_id"] = trace_id
                    invocation["start_span_id"] = span_id
                    invocation['start_trace_flags'] = trace_flags
                    invocation['start_tracestate'] = tracestate
                    break

        _runtime._update_session_context(session_key, mutate)
        for invocation in reversed(session_ctx.get(collection, [])):
            if invocation.get(identity_key) == data.get(identity_key):
                invocation["start_trace_id"] = trace_id
                invocation["start_span_id"] = span_id
                invocation['start_trace_flags'] = trace_flags
                invocation['start_tracestate'] = tracestate
                break


    def _initial_span_attributes(self, role, event, data, model=None, *, session_ctx=None):
        """Make known semantic identity available when the SDK samples a span."""
        _runtime = self
        attrs = operation_attributes(role, event, data)
        model, provider, _basis = _runtime.models.resolve(data, session_ctx, model)
        if provider:
            attrs['gen_ai.provider.name'] = provider
        if isinstance(model, str) and model:
            attrs['gen_ai.request.model'] = model
        conversation = data.get('conversation_id') or data.get('session_id')
        if isinstance(conversation, str) and conversation:
            attrs['gen_ai.conversation.id'] = conversation
        return attrs


    def _populate_span(self, span, event_name: str, data: dict, ide: str, session_ctx: Optional[dict] = None, batch_model: Optional[str] = None, *, span_role: str = 'callback') -> None:
        """Enrich the active span, emit its correlated hook log, then set status."""
        _runtime = self
        enrichment.populate_span(
            span, event_name, data, ide, session_ctx=session_ctx, batch_model=batch_model,
            capture_policy=_runtime._CAPTURE_POLICY, attach_os_attributes=_runtime._ATTACH_OS_ATTRIBUTES_PER_SPAN,
            span_role=span_role, preview_limit=self.context.settings.text_preview_max_chars,
            configured_model=self.models.configured_model,
        )
        _runtime._emit_event_log(event_name, data)
        _runtime._apply_operation_status(span, event_name, data)


    def _flush_generation_unlocked(self, tracer, gen_key: str, session_ctx: Optional[dict], ide: str, flush: bool = True) -> bool:
        """Flush buffered generation events as a subtree under the session trace."""
        _runtime = self
        batch = _runtime._snapshot_generation(gen_key, session_ctx)
        consumed = {_runtime._batch_record_key(entry) for entry in batch}
        if not batch:
            return _runtime._ack_batch_snapshot(gen_key, consumed)

        for entry in batch:
            entry["data"] = enrich_buffered_event(
                entry.get("data") or {},
                session_ctx,
            )

        identity_path = _runtime._batch_path(gen_key) + '.identity.json'
        try:
            with open(identity_path, encoding='utf-8') as fh:
                identity = json.load(fh)
        except FileNotFoundError:
            identity = {'span_id': new_span_id(), 'trace_id': (session_ctx or {}).get('trace_id') or _runtime.new_uuid().hex,
                        'callbacks': {}}
        for entry in batch:
            key = entry.get('span_id') or (entry.get('data') or {}).get('_hook_event_id')
            if key is None:
                key = str(batch.index(entry))
            entry['span_id'] = identity['callbacks'].setdefault(key, entry.get('span_id') or new_span_id())
        _runtime._atomic_write_json(identity_path, identity)
        if session_ctx is not None:
            session_ctx['identity_committed'] = True
            owner = _session_key(batch[0].get('data') or {})
            if owner:
                _runtime._update_session_context(owner, lambda latest: latest.__setitem__('identity_committed', True))
        intervals, terminals = batch_timing(batch)
        first_ts = batch[0].get("timestamp_ns") or _runtime.clock.time_ns()
        last_ts = batch[-1].get("timestamp_ns") or _runtime.clock.time_ns()
        generation_timing = identity.setdefault('generation_timing', {'start': first_ts, 'end': last_ts})

        # Use session trace context if available, so this generation shares the trace_id
        parent_ctx = _runtime._session_trace_context(session_ctx)

        # Scan batch for model (Fix B)
        batch_model = next(
            (_first_present(e["data"], ("request_model", "model", "model_name"))
             for e in batch
             if _first_present(e["data"], ("request_model", "model", "model_name"))),
            None
        )
        repo_root = (session_ctx or {}).get("repo_root")
        memory_summary = aggregate_generation_memory(batch, repo_root=repo_root)
        first_event_data = batch[0].get("data") if batch else {}
        # A prompt may precede native BeforeModel evidence. Resolve generation
        # identity at first export, then persist it with the stable export IDs.
        generation_data = {key: value for key, value in first_event_data.items()
                           if key != '_hook_model_identity' or batch[0].get('event') not in _GENERATION_START_EVENTS}
        generation_identity = identity.setdefault('model_identity', _runtime.models.freeze(generation_data, session_ctx, batch_model)['_hook_model_identity'])
        generation_data['_hook_model_identity'] = generation_identity
        generation_data['_hook_model_exported'] = True
        model_identities = identity.setdefault('model_identities', {})
        scope_timings = identity.setdefault('scope_timings', {})
        deferred_ids = set(((session_ctx or {}).get('batch_scope_sources') or {}).get(gen_key, []))
        for idx, terminal in enumerate(terminals):
            start_identity = (batch[idx].get('data') or {}).get('_hook_model_identity')
            if terminal and start_identity is not None and scope_role(batch[idx].get('event')) in {'tool', 'subagent'}:
                terminal['data'] = {**terminal['data'], '_hook_model_identity': start_identity}
        for idx, entry in enumerate(batch):
            evt, evt_data = entry.get('event') or 'unknown', entry.get('data') or {}
            role = 'callback' if evt_data.get('_mcp_correlated_evidence') or evt_data.get('_hook_tool_alias') else scope_role(evt)
            terminal = terminals[idx] if role in {'tool', 'subagent'} else None
            scope_data = completed_data(evt_data, terminal['data'], terminal['event']) if terminal else evt_data
            if (entry['span_id'] in deferred_ids or session_ctx and not terminal
                    and (evt_data.get('agent_id') or evt_data.get('subagent_id')) and role in {'tool', 'subagent'}):
                continue  # Unemitted scopes may still receive direct terminal facts.
            snapshot = model_identities.setdefault(entry['span_id'], _runtime.models.freeze(scope_data, session_ctx, batch_model)['_hook_model_identity'])
            entry['export_data'] = {**scope_data, '_hook_model_identity': snapshot, '_hook_model_exported': True}
            end, basis, missing = intervals[idx]
            if session_ctx and session_ctx.get('finalizing') and role in {'tool', 'subagent'} and not terminal:
                end, basis, missing = session_ctx.get('end_time_ns') or last_ts, session_ctx.get('end_reason', 'timeout'), True
            scope_timings.setdefault(entry['span_id'], {'start': entry.get('timestamp_ns') or _runtime.clock.time_ns(),
                                                       'end': end, 'basis': basis, 'missing': missing})
        _runtime._atomic_write_json(identity_path, identity)

        span_kind = _runtime.SpanKind.INTERNAL if _runtime.SpanKind is not None else None
        with export_identity(identity['trace_id'], identity['span_id']):
            gen_span = tracer.start_span(
                operation_span_name('generation', 'UserPromptSubmit', first_event_data), kind=span_kind,
                attributes=_runtime._initial_span_attributes('generation', 'UserPromptSubmit', generation_data, batch_model, session_ctx=session_ctx),
                context=parent_ctx, start_time=generation_timing['start'],
            )
        gen_ctx = _runtime.trace.set_span_in_context(gen_span)
        agent_parents = {item['agent_id']: item['start_span_id']
                         for item in (session_ctx or {}).get('agent_invocations', [])
                         if item.get('agent_id') and item.get('start_span_id')}
        tool_parents = {(item.get('agent_id'), item['tool_use_id']): item['start_span_id']
                        for item in (session_ctx or {}).get('tool_invocations', [])
                        if item.get('tool_use_id') and item.get('start_span_id')}
        parent_contexts = {item['start_span_id']: _runtime._make_trace_context(
            identity['trace_id'], item['start_span_id'],
            item.get('start_trace_flags', (session_ctx or {}).get('trace_flags', '01')),
            item.get('start_tracestate', (session_ctx or {}).get('tracestate')),
        ) for item in [*(session_ctx or {}).get('tool_invocations', []), *(session_ctx or {}).get('agent_invocations', [])]
            if item.get('start_span_id')}
        deferred = []
        with _runtime._span_context(gen_span):
            gen_span.set_attribute("o11y.span.role", "generation")
            gen_span.set_attribute("o11y.client.generation_id", gen_key)
            _set_if_present(
                gen_span,
                "o11y.client.session_id",
                _session_key(first_event_data) or (session_ctx or {}).get("session_id"),
            )
            gen_span.set_attribute("o11y.client.event.count", len(batch))
            _set_if_present(gen_span, "o11y.client.agent_id", (session_ctx or {}).get("root_agent_id"))
            _set_if_present(gen_span, "gen_ai.conversation.id", first_event_data.get('conversation_id') or
                            (session_ctx or {}).get('conversation_id') or _session_key(first_event_data) or (session_ctx or {}).get("session_id"))
            _apply_memory_summary_attrs(gen_span, "o11y.client.memory", memory_summary)
            _set_client_identity_attributes(gen_span, ide, data=first_event_data, session_ctx=session_ctx)
            _apply_enrichment_attributes(gen_span, first_event_data, session_ctx=session_ctx)
            _runtime._log_with_span(_runtime._LOGGER, logging.INFO, gen_span, "Generation span: gen_key=%s events=%d", gen_key, len(batch))

            for idx, entry in enumerate(batch):
                evt = entry.get("event") or "unknown"
                evt_data = entry.get("data") or {}
                ts = entry.get("timestamp_ns") or _runtime.clock.time_ns()
                next_ts, timing_basis, missing_end = intervals[idx]

                callback_parent = gen_ctx
                agent_id = evt_data.get('agent_id') or evt_data.get('subagent_id')
                tool_id = evt_data.get('tool_use_id') or evt_data.get('tool_call_id') or evt_data.get('call_id')
                parent_id = agent_parents.get(agent_id) if evt != 'SubagentStart' else agent_parents.get(evt_data.get('parent_agent_id'))
                if tool_id and (evt in {'PostToolUse', 'PostToolUseFailure', 'AfterMCPExecution', 'AfterShellExecution'}
                                or evt_data.get('_hook_tool_alias')):
                    parent_id = tool_parents.get((agent_id, tool_id)) or parent_id
                if parent_id:
                    callback_parent = parent_contexts.get(parent_id) or _runtime._make_trace_context(
                        identity['trace_id'], parent_id, (session_ctx or {}).get('trace_flags', '01'),
                        (session_ctx or {}).get('tracestate'),
                    )
                if evt == 'SubagentStart' and agent_id:
                    agent_parents[agent_id] = entry['span_id']
                if evt in {'PreToolUse', 'BeforeMCPExecution', 'BeforeShellExecution'} and tool_id and not evt_data.get('_hook_tool_alias'):
                    tool_parents[(agent_id, tool_id)] = entry['span_id']
                role = ('callback' if evt_data.get('_mcp_correlated_evidence') or evt_data.get('_hook_tool_alias') else scope_role(evt))
                if entry['span_id'] in deferred_ids:
                    continue
                if (session_ctx and not terminals[idx]
                        and agent_id and role in {'subagent', 'tool'}):
                    deferred.append({'name': operation_span_name(role, evt, evt_data), 'role': role,
                                     'event': evt, 'span_id': entry['span_id'], 'trace_id': identity['trace_id'],
                                     'parent_span_id': parent_id or identity['span_id'], 'start': ts, 'data': evt_data,
                                     'invocation': tool_id, 'generation_key': gen_key, 'batch_scope': True, 'batch_delivery': True})
                    continue
                timing = scope_timings[entry['span_id']]
                ts, next_ts, timing_basis, missing_end = timing['start'], timing['end'], timing['basis'], timing['missing']
                scope_data = entry['export_data']
                with export_identity(identity['trace_id'], entry['span_id']):
                    span = tracer.start_span(
                        operation_span_name(role, evt, evt_data), kind=span_kind,
                        attributes=_runtime._initial_span_attributes(role, evt, scope_data, batch_model, session_ctx=session_ctx),
                        context=callback_parent, start_time=ts,
                        links=_runtime._event_span_links(evt_data, session_ctx),
                    )
                span.set_attribute('o11y.timing.basis', timing_basis)
                parent_contexts[entry['span_id']] = _runtime.trace.set_span_in_context(span)
                span.set_attribute('o11y.timing.inferred', timing_basis != 'matching_callback')
                if missing_end:
                    span.set_attribute('o11y.timing.missing_end', True)
                with _runtime._span_context(span):
                    _runtime._populate_span(span, evt, scope_data, ide, session_ctx=session_ctx, batch_model=batch_model, span_role=role)
                    _runtime._remember_agent_span_context(
                        _session_key(evt_data),
                        session_ctx,
                        evt,
                        evt_data,
                        span,
                    )
                span.set_attribute('o11y.span.role', role)
                span.end(end_time=next_ts)
                if role == 'tool':
                    _runtime._register_cursor_subagent_result(session_ctx, scope_data, span)

            terminal = next((entry for entry in reversed(batch) if entry.get('event') in {'Stop', 'StopFailure', 'Interrupt'}
                             and not (entry.get('data') or {}).get('_hook_generation_pending')
                             and event_branch(entry.get('data') or {}) == event_branch(first_event_data)), None)
            if terminal:
                _runtime._apply_operation_status(gen_span, terminal['event'], terminal['data'])
            gen_span.end(end_time=generation_timing['end'])

        owner = _session_key(first_event_data) or (session_ctx or {}).get('session_id')
        if owner:
            _runtime._update_session_context(owner, lambda latest: _runtime._install_batch_handoff(latest, gen_key, deferred, last_ts, identity))
        success = not flush or _runtime._force_flush_provider(authoritative_signal="traces")
        if success:
            if session_ctx is not None:
                session_memory = session_ctx.setdefault("memory", {})
                merge_memory_summaries(session_memory, memory_summary, repo_root=repo_root)
            if not _runtime._ack_batch_snapshot(gen_key, consumed):
                return False
            if owner:
                _runtime._update_session_context(owner, lambda latest: latest.get('batch_scope_sources', {}).pop(gen_key, None))
            try:
                os.remove(identity_path)
            except FileNotFoundError:
                pass
        else:
            identity['attempts'] = identity.get('attempts', 0) + 1
            if identity['attempts'] >= _runtime._CAPTURE_POLICY.max_export_attempts:
                _runtime._atomic_write_json(identity_path + '.quarantine.json', {
                    'identity': identity, 'events': batch, 'session_context': session_ctx,
                    'policy_id': _runtime._CAPTURE_POLICY.fingerprint, 'reason': 'export_attempts_exhausted',
                })
                retired = _runtime._ack_batch_snapshot(gen_key, consumed, retire=True)
                if owner:
                    _runtime._update_session_context(owner, lambda latest: latest.get('batch_scope_sources', {}).pop(gen_key, None))
                if retired:
                    os.remove(identity_path)
                else:
                    identity['attempts'] = 0
                    _runtime._atomic_write_json(identity_path, identity)
                _runtime._LOGGER.error('Generation export attempts exhausted; policy-filtered records quarantined')
            else:
                _runtime._atomic_write_json(identity_path, identity)
        _runtime._LOGGER.info("Flushed generation %s (%d events)", gen_key, len(batch))
        return success


    def _flush_generation(self, tracer, gen_key: str, session_ctx: Optional[dict], ide: str, flush: bool = True) -> bool:
        """Serialize generation flushes so duplicate Stop/SessionEnd callbacks are idempotent."""
        _runtime = self
        safe_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", gen_key)
        lock_path = os.path.join(_runtime._LOCK_DIR, f"flush_{safe_key}.lock")
        with _runtime._acquire_lock(lock_path):
            return _runtime._flush_generation_unlocked(tracer, gen_key, session_ctx, ide, flush=flush)


    def _flush_session(self, tracer, session_key: str, session_ctx: dict, ide: str, flush: bool = True, *, session_events=None) -> bool:
        """Emit the root session span covering the full session duration."""
        _runtime = self
        start_ns = session_ctx.get("start_time_ns") or _runtime.clock.time_ns()
        end_ns = session_ctx.get("end_time_ns") or _runtime.clock.time_ns()
        session_batch = sorted(
            _runtime._load_batch_events(f"{session_key}_session") if session_events is None else session_events,
            key=lambda e: e.get("timestamp_ns") or 0,
        )
        first_event_data = session_batch[0].get("data") if session_batch else {}
        child = session_ctx.get('cursor_subagent') if ide == 'cursor' else None
        role = 'subagent' if child else 'session'

        parent_ctx = _runtime._session_trace_context(session_ctx)

        span_kind = _runtime.SpanKind.INTERNAL if _runtime.SpanKind is not None else None
        # Children already reference this persisted session ID. The session itself
        # is parented only to a validated upstream context, never to itself.
        parent_ctx = (_runtime._make_trace_context(session_ctx['trace_id'], session_ctx['upstream_parent_span_id'],
                                        session_ctx.get('trace_flags', '01'), session_ctx.get('tracestate'))
                      if session_ctx.get('upstream_parent_span_id') else None)
        with export_identity(session_ctx['trace_id'], session_ctx.get('session_span_id') or new_span_id()):
            session_span = tracer.start_span(
                'invoke_agent' if child else "o11y.client.session", kind=span_kind,
                context=parent_ctx, start_time=start_ns,
                attributes=_runtime._initial_span_attributes(role, '', first_event_data, session_ctx=session_ctx) if child else None,
                links=([_runtime.Link(_runtime.SpanContext(trace_id=int(child['parent_trace_id'], 16),
                                         span_id=int(child['parent_span_id'], 16), is_remote=False,
                                         trace_flags=_runtime.TraceFlags(int(child.get('parent_trace_flags', '01'), 16)),
                                         trace_state=_runtime.TraceState.from_header([child['parent_tracestate']])
                                         if child.get('parent_tracestate') else _runtime.TraceState()),
                             attributes={'o11y.client.link.type': 'delegation'})]
                       if child and session_ctx.get('cursor_subagent_link_only') else []),
            )
        with _runtime._span_context(session_span):
            for entry in session_batch:
                data = entry.get("data") or {}
                event = entry["event"]
                timestamp = entry.get("timestamp_ns") or end_ns
                with export_identity(session_ctx['trace_id'], entry.get('span_id') or new_span_id()):
                    hook_span = tracer.start_span(
                        f"o11y.client.hook.{event}", kind=span_kind,
                        context=_runtime.trace.set_span_in_context(session_span), start_time=timestamp,
                        links=_runtime._event_span_links(data, session_ctx),
                    )
                with _runtime._span_context(hook_span):
                    _runtime._populate_span(hook_span, event, data, ide, session_ctx=session_ctx)
                hook_span.end(end_time=timestamp)
            session_span.set_attribute("o11y.span.role", role)
            session_span.set_attribute("o11y.client.session_id", session_key)
            _set_if_present(session_span, "o11y.client.agent_id", session_ctx.get("root_agent_id"))
            if child:
                if session_ctx.get('root_agent_id_source') != 'provider':
                    session_span.set_attribute('o11y.client.agent_id', child['child_session_id'])
                session_span.set_attribute('o11y.client.parent_session_id', child['parent_session_id'])
                session_span.set_attribute('o11y.client.parent_agent_id_source', 'native_tool_result')
            session_span.set_attribute("gen_ai.conversation.id", session_ctx.get("conversation_id") or session_ctx.get("session_id") or session_key)
            _set_if_present(
                session_span,
                "o11y.client.agent_id_source",
                session_ctx.get("root_agent_id_source"),
            )
            _set_client_identity_attributes(session_span, ide, data=first_event_data, session_ctx=session_ctx)
            session_span.set_attribute("o11y.client.generation_count", session_ctx.get("generation_count", 0))
            session_span.set_attribute("o11y.client.session.duration_ms", (end_ns - start_ns) // 1_000_000)
            reason = session_ctx.get('end_reason')
            basis = ('maintenance_timeout' if reason == 'timeout' else 'matching_callback' if reason == 'session_end'
                     else 'native_tool_result' if reason == 'native_tool_result' else 'observation')
            session_span.set_attribute('o11y.timing.basis', basis)
            session_span.set_attribute('o11y.timing.inferred', reason != 'session_end')
            if reason in {'timeout', 'native_tool_result'}:
                session_span.set_attribute('o11y.timing.missing_end', True)
            _apply_enrichment_attributes(session_span, first_event_data, session_ctx=session_ctx)
            _apply_memory_summary_attrs(session_span, "o11y.client.memory", session_ctx.get("memory", {}))
            _runtime._log_with_span(_runtime._LOGGER, logging.INFO, session_span, "Session span: session=%s", session_key)
            session_span.end(end_time=end_ns)

        success = not flush or _runtime._force_flush_provider(authoritative_signal="traces")
        trace_id = session_ctx.get("trace_id", "unknown")
        _runtime._LOGGER.info("Flushed session %s (trace_id=%s)", session_key, trace_id)
        return success


    def _drain_closed_session_observations(self, tracer, ide):
        """Retry persisted callbacks with their original parent or standalone identity."""
        _runtime = self
        directory = os.path.join(os.path.dirname(_runtime._SESSION_DIR), 'closed-events')
        if not os.path.isdir(directory):
            return
        # Serialize exporters, not producers: observations persist without waiting
        # for the network and each accepted immutable file acknowledges only itself.
        with _runtime._acquire_lock(os.path.join(_runtime._LOCK_DIR, 'closed-events-export.lock')):
            matched = 0
            for name in sorted(os.listdir(directory)):
                path = os.path.join(directory, name)
                if not name.endswith('.json'):
                    continue
                try:
                    with open(path, encoding='utf-8') as stream:
                        record = json.load(stream)
                    if not isinstance(record, dict) or not isinstance(record.get('ide'), str):
                        raise ValueError('invalid callback record')
                    if record['ide'] != ide:
                        continue
                    context, data = record.get('context'), record.get('data')
                    standalone = record.get('kind') == 'standalone'
                    if (not isinstance(context, dict) or not isinstance(data, dict)
                            or record.get('kind') not in (None, 'standalone')
                            or not ProviderEventAdapter._native_trace_id(context.get('trace_id'))
                            or not ProviderEventAdapter._native_span_id(record.get('span_id'))
                            or not isinstance(record.get('event'), str) or not record['event']
                            or type(record.get('timestamp_ns')) is not int or record['timestamp_ns'] <= 0
                            or type(record.get('attempts', 0)) is not int or record.get('attempts', 0) < 0):
                        raise ValueError('invalid callback record')
                    if standalone:
                        if (record.get('session_id') is not None or context.get('session_span_id') is not None
                                or (context.get('upstream_parent_span_id') is not None
                                    and not ProviderEventAdapter._native_span_id(context['upstream_parent_span_id']))):
                            raise ValueError('invalid standalone callback record')
                    elif (not isinstance(record.get('session_id'), str)
                          or not ProviderEventAdapter._native_span_id(context.get('session_span_id'))):
                        raise ValueError('invalid session callback record')
                except (ValueError, TypeError, RecursionError):
                    os.replace(path, path + '.invalid')
                    _runtime._LOGGER.error('Invalid late callback record retained separately')
                    continue
                if matched >= 16:
                    break
                matched += 1
                if _runtime._local_spans_enabled():
                    _runtime._enable_file_exporter(_runtime._local_span_path(record.get('session_id')),
                                          expected_session_key=record.get('session_id'), standalone_only=standalone)
                if standalone:
                    from opentelemetry.context import Context
                    parent = (_runtime._make_trace_context(context['trace_id'], context['upstream_parent_span_id'],
                                                  context.get('trace_flags', '01'), context.get('tracestate'))
                              if context.get('upstream_parent_span_id') else Context())
                else:
                    parent = _runtime._session_trace_context(context)
                with contextlib.ExitStack() as identities:
                    if standalone:
                        token = _runtime._STANDALONE_FILE_IDENTITY.set((
                            _runtime._local_span_path(None), int(context['trace_id'], 16), int(record['span_id'], 16),
                        ))
                        identities.callback(_runtime._STANDALONE_FILE_IDENTITY.reset, token)
                    with export_identity(context['trace_id'], record['span_id']):
                        span = tracer.start_span('o11y.client.hook.' + record['event'],
                                                 context=parent,
                                                 start_time=record['timestamp_ns'], kind=_runtime.SpanKind.INTERNAL,
                                                 attributes=_runtime._initial_span_attributes('callback', record['event'], data,
                                                                                     session_ctx=None if standalone else context),
                                                 links=_runtime._event_span_links(data, None if standalone else context))
                    with _runtime._span_context(span):
                        _runtime._populate_span(span, record['event'], data, record['ide'], session_ctx=None if standalone else context)
                    if standalone:
                        span.set_attribute('o11y.timing.basis', 'observation')
                        span.set_attribute('o11y.timing.inferred', True)
                    span.end(end_time=record['timestamp_ns'])
                    success = _runtime._force_flush_provider(authoritative_signal='traces')
                if success:
                    os.remove(path)
                else:
                    record['attempts'] = record.get('attempts', 0) + 1
                    if record['attempts'] >= _runtime._CAPTURE_POLICY.max_export_attempts:
                        _runtime._atomic_write_json(os.path.join(_runtime._BATCH_DIR, record['span_id'] + '.quarantine.json'), {
                            'record': record, 'policy_id': _runtime._CAPTURE_POLICY.fingerprint,
                            'reason': 'export_attempts_exhausted',
                        })
                        os.remove(path)
                        _runtime._LOGGER.error('Late callback export attempts exhausted; policy-filtered record quarantined')
                    else:
                        _runtime._atomic_write_json(path, record)
                    return


    def _execution_owner(self, context):
        _runtime = self
        return (context.get('session_span_id'), context.get('execution_epoch', 0))


    def _execution_signature(self, context):
        _runtime = self
        return (context.get('session_span_id'), context.get('execution_epoch', 0), context.get('observation_revision', 0))


    def _ack_session_root(self, session_key, filename, expected):
        _runtime = self
        with open(os.path.join(_runtime._BATCH_DIR, filename), encoding='utf-8') as stream:
            accepted_context = json.load(stream)['context']
        with _runtime._acquire_lock(_runtime._session_lock_path(session_key)):
            latest = _runtime._load_session_context(session_key)
            if latest and _runtime._execution_signature(latest) == expected:
                _runtime._remember_closed_session(session_key, accepted_context)
                _runtime._clear_batch_events(f'{session_key}_session')
                _runtime._clear_session_context(session_key)
            elif latest and latest.get('session_span_id') != expected[0]:
                _runtime._remember_closed_session(session_key, accepted_context)
                # A new execution already owns the native session ID. Retire only
                # this accepted prior root, never its successor's callback journal.
                pending = latest.get('pending_session_exports', [])
                latest['pending_session_exports'] = [item for item in pending if item != filename]
                _runtime._atomic_write_json(_runtime._session_path(session_key), latest)
            elif latest:
                return False  # A producer appended more observations to this root.
            else:
                _runtime._remember_closed_session(session_key, accepted_context)
        os.remove(os.path.join(_runtime._BATCH_DIR, filename))
        return True


    def _resume_session_context(self, session_key, data, ide, event_name, *, expected_context=None):
        """Accept new observations while retaining immutable failed root exports."""
        _runtime = self
        def resume(latest):
            if expected_context and _runtime._execution_owner(latest) != _runtime._execution_owner(expected_context):
                return False
            if not latest.get('finalizing') and not latest.get('root_end_requested') and latest.get('end_reason') != 'session_end':
                return True
            root_identities = (None, latest.get('root_agent_id'), session_key)
            if event_name not in _SESSION_START_EVENTS | _GENERATION_START_EVENTS or data.get('agent_id') not in root_identities:
                return True
            if latest.get('root_export_file'):
                pending = [*latest.get('pending_session_exports', []), latest['root_export_file']]
                fresh = _runtime._new_session_context(data, ide)
                fresh.update(session_id=session_key, pending_session_exports=pending,
                             execution_epoch=latest.get('execution_epoch', 0) + 1)
                latest.clear()
                latest.update(fresh)
                _runtime._clear_batch_events(f'{session_key}_session')
            else:
                latest.pop('finalizing', None)
                latest.pop('end_time_ns', None)
                latest.pop('end_reason', None)
                latest.pop('root_end_requested', None)
                latest['execution_epoch'] = latest.get('execution_epoch', 0) + 1
            return True
        if event_name not in _SESSION_END_EVENTS:
            context, owned = _runtime._update_session_context(session_key, resume)
            return expected_context if expected_context and not owned else context
        return expected_context or _runtime._load_session_context(session_key)


    def _observe_session_start(self, session_key, data, ide, *, expected_context=None):
        _runtime = self
        if expected_context is None:
            _runtime._create_session_context(session_key, data, ide)
        def observe(latest):
            epoch = latest.get('execution_epoch', 0)
            if latest.get('observed_start_epoch') == epoch:
                return False
            latest['observed_start_epoch'] = epoch
            timestamp = data.get('_hook_event_time_ns') or data.get('_hook_observed_time_ns')
            if timestamp:
                latest['start_time_ns'] = min(latest.get('start_time_ns') or timestamp, timestamp)
            _runtime.models.prune(latest, data.get('_hook_observed_time_ns') or _runtime.clock.time_ns(), _runtime._state_ttl_seconds())
            data.update(_runtime.models.freeze(data, latest))
            _runtime._append_batch_event(f'{session_key}_session', 'SessionStart', data)
            latest['observation_revision'] = latest.get('observation_revision', 0) + 1
            return True
        return _runtime._update_callback_context(session_key, 'SessionStart', data, ide, expected_context, observe)


    def _root_export_snapshot(self, session_key, session_ctx, expected):
        _runtime = self
        def freeze(latest):
            if _runtime._execution_signature(latest) != expected:
                return None
            filename = latest.get('root_export_file') or new_span_id() + '.session-export.json'
            path = os.path.join(_runtime._BATCH_DIR, filename)
            if latest.get('root_export_file'):
                with open(path, encoding='utf-8') as stream:
                    snapshot = json.load(stream)
            else:
                snapshot = {'context': dict(session_ctx), 'events': []}
            # The root's identity/times stay frozen. Later observations of that
            # execution retain their own stable callback identities in its journal.
            known = {_runtime._batch_record_key(item) for item in snapshot['events']}
            snapshot['events'].extend(item for item in _runtime._load_batch_events(f'{session_key}_session')
                                      if _runtime._batch_record_key(item) not in known)
            _runtime._atomic_write_json(path, snapshot)
            latest['root_export_file'] = filename
            return filename, snapshot
        _, result = _runtime._update_session_context(session_key, freeze)
        return result


    def _drain_prior_session_exports(self, tracer, session_key, session_ctx, ide, flush):
        _runtime = self
        for filename in list(session_ctx.get('pending_session_exports', [])):
            path = os.path.join(_runtime._BATCH_DIR, filename)
            with open(path, encoding='utf-8') as stream:
                snapshot = json.load(stream)
            if not _runtime._flush_session(tracer, session_key, snapshot['context'], ide, flush=flush,
                                  session_events=snapshot['events']):
                return False
            session_ctx['pending_session_exports'].remove(filename)
            _runtime._update_session_context(session_key, lambda latest: latest.__setitem__(
                'pending_session_exports', [item for item in latest.get('pending_session_exports', []) if item != filename]))
            os.remove(path)
        return True


    def _finalize_session(self,
        tracer,
        session_key: str,
        session_ctx: Optional[dict],
        ide: str,
        *,
        flush: bool = True,
        end_data: Optional[dict] = None,
    ) -> bool:
        """Flush every session-owned batch, emit one root, then clean all state."""
        _runtime = self
        safe_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", session_key)
        finalize_lock = os.path.join(_runtime._LOCK_DIR, f"finalize_{safe_key}.lock")
        with _runtime._acquire_lock(finalize_lock):
            latest = _runtime._load_session_context(session_key)
            if session_ctx and latest and _runtime._execution_owner(latest) != _runtime._execution_owner(session_ctx):
                return False
            if (ide == 'copilot' and end_data is not None and latest
                    and any(item.get('state') == 'open' for item in latest.get('agent_invocations', []))):
                _runtime._update_session_context(session_key, lambda current: current.update({
                    'root_end_requested': True,
                    'end_time_ns': current.get('end_time_ns') or end_data.get('_hook_event_time_ns') or _runtime.clock.time_ns(),
                    'end_reason': 'session_end',
                }))
                return False
            def begin_finalizing(current):
                if session_ctx and _runtime._execution_owner(current) != _runtime._execution_owner(session_ctx):
                    return False
                current.update({'finalizing': True,
                                'end_time_ns': current.get('end_time_ns') or (end_data or {}).get('_hook_event_time_ns') or _runtime.clock.time_ns(),
                                'end_reason': current.get('end_reason') or ('session_end' if end_data else 'timeout')})
                return True

            current_ctx, accepted = _runtime._update_session_context(session_key, begin_finalizing)
            if not current_ctx:
                return True
            if accepted is False:
                return False
            session_ctx = current_ctx
            expected_execution = _runtime._execution_signature(session_ctx)
            pending = _runtime._pending_batch_keys_for_session(session_key, session_ctx)
            session_ctx, _result = _runtime._update_session_context(session_key, lambda latest: latest.__setitem__(
                'generation_count', max(latest.get('generation_count', 0), len(pending))))
            for gen_key in pending:
                if not _runtime._flush_generation(tracer, gen_key, session_ctx, ide, flush=flush):
                    return False
                _runtime._complete_generation_state(session_key, gen_key, memory=session_ctx.get('memory'))
            # A batch handoff can install scopes and drain late terminals. Close
            # unresolved scopes only after those observations have been applied.
            session_ctx = _runtime._load_session_context(session_key) or session_ctx
            if _runtime._execution_signature(session_ctx) != expected_execution:
                return False
            if not _runtime._finalize_cursor_subagents(tracer, session_key, session_ctx, flush=flush):
                return False
            if any(session_ctx.get(key) for key in ('stream_scopes', 'stream_outbox', 'stream_generations')):
                # Maintenance closes missing scope callbacks, without fabricating a
                # callback log or changing the original observed timestamps.
                if not _runtime._emit_streaming_event(tracer, session_key, 'SessionEnd', {
                    'session_id': session_key, '_hook_observed_time_ns': session_ctx['end_time_ns'],
                    '_scope_closure_only': True, '_hook_timeout': session_ctx['end_reason'] == 'timeout',
                }, ide, None, expected_execution=expected_execution):
                    return False
            if not _runtime._drain_prior_session_exports(tracer, session_key, session_ctx, ide, flush):
                return False
            frozen = _runtime._root_export_snapshot(session_key, session_ctx, expected_execution)
            if frozen is None:
                return False
            filename, snapshot = frozen
            if not _runtime._flush_session(tracer, session_key, snapshot['context'], ide, flush=flush,
                                  session_events=snapshot['events']):
                return False
            return _runtime._ack_session_root(session_key, filename, expected_execution)


    def main(self) -> int:
        _runtime = self
        _runtime._bootstrap()

        started = _runtime.clock.monotonic()
        if _safe_bool(_runtime.getenv("IDE_OTEL_LOG_EVENTS", "")):
            # Very early log to stderr to show the hook is alive
            sys.stderr.write(f"Hook starting (pid={os.getpid()})\n")
        try:
            _runtime._apply_config_env(_runtime._load_config())
        except ValueError as exc:
            # A bad capture policy must neither export unfiltered data nor prevent
            # the harness from continuing its work.
            _runtime._LOGGER.error("Hook telemetry disabled: %s", exc)
            raw_input = _runtime._load_input()
            data = _normalize_input_data({key: value for key, value in raw_input.items() if not key.startswith('_')}
                                         if isinstance(raw_input, dict) else {})
            ide = _runtime._detect_ide(data)
            event = _runtime._event_adapter_for(ide).canonical_event_name(_get_event_name(data, override=_runtime._CLI_HOOK_EVENT))
            _runtime._emit_stdout_response(event, ide, data)
            return 0
        _runtime._configure_logging()

        input_data = _runtime._load_input()
        if not isinstance(input_data, dict):
            input_data = {}
        observed_time_ns = _runtime.clock.time_ns()
        original_data = data = _normalize_input_data(input_data)
        raw_event = _get_event_name(data, override=_runtime._CLI_HOOK_EVENT)
        ide = _runtime._detect_ide(data)
        from otel_hooks.managed import should_skip
        if should_skip(ide, _runtime._CLI_REGISTRATION_SCOPE, raw_event):
            event = _runtime._event_adapter_for(ide).canonical_event_name(raw_event)
            _runtime._emit_stdout_response(event, ide, data)
            return 0
        captured_payload = _runtime._CAPTURE_POLICY.filter(input_data)
        # Never trust incoming private keys as runtime-generated state.
        parser_input = {k: v for k, v in captured_payload.items() if not k.startswith("_")}
        # Filtering preserves leaf types. Compare before aliases are added, which
        # could otherwise hide changed values through Python's True == 1 equality.
        input_unchanged = parser_input == input_data
        data = _normalize_input_data(parser_input)
        if ide == 'copilot':
            with _runtime._acquire_lock(os.path.join(_runtime._LOCK_DIR, 'session_ownership.lock')):
                data = NativeSessionOwners(os.path.join(os.path.dirname(_runtime._SESSION_DIR), 'owners')).resolve(
                    ide, _runtime._event_adapter_for(ide).canonical_event_name(raw_event), data,
                )
        short_hook = ide == "codex" and raw_event in {"SessionEnd", "Interrupt"}
        # Leave one second of Codex's three-second budget for startup and local I/O.
        _runtime._EXPORT_DEADLINE = started + 2.0 if short_hook else None
        if not short_hook:
            _runtime._cleanup_state()
        initial_session_key = None if data.get('_hook_unresolved_session_owner') else _session_key(data)
        arguments = dict(input_data=input_data, original_data=original_data, data=data, ide=ide, raw_event=raw_event,
                         captured_payload=captured_payload, input_unchanged=input_unchanged,
                         observed_time_ns=observed_time_ns, initial_session_key=initial_session_key)
        return _runtime._process_callback(**arguments)


    def _process_callback(self, *, input_data, original_data, data, ide, raw_event, captured_payload, input_unchanged, observed_time_ns, initial_session_key) -> int:
        _runtime = self
        initial_session_ctx = _runtime._load_session_context(initial_session_key)
        adapter = _runtime._event_adapter_for(ide)
        canonical_event = adapter.parse(
            raw_event,
            data,
            session_ctx=initial_session_ctx,
        )
        event_name = canonical_event.event_name
        data = canonical_event.to_lifecycle_data()
        # Resolve provider evidence before capture can omit discriminating fields
        # (for example Claude transcript_path alongside a shared turn_id). Persist
        # only the canonical identity, never the omitted source value. Incoming
        # private fields cannot supply this runtime-owned observation.
        observed_engine = _resolved_agent_engine(
            {**{key: value for key, value in original_data.items() if not key.startswith('_')},
             '_hook_original_event': raw_event},
            initial_session_ctx, ide=ide,
        )
        data['_hook_observed_agent_engine'] = observed_engine or ide
        # Pure parsing can retain identity and length/hash facts from omitted
        # conversation content, without persisting that content.
        observed = canonical_event if input_unchanged else adapter.parse(
            raw_event, {key: value for key, value in original_data.items() if not key.startswith('_')},
            session_ctx=initial_session_ctx,
        )
        observed_payload = data if observed is canonical_event else observed.to_lifecycle_data()
        if observed_payload.get('_hook_generation_pending'):
            data['_hook_generation_pending'] = True
        if observed_payload.get('_hook_spawned_agent_id'):
            data['_hook_spawned_agent_id'] = observed_payload['_hook_spawned_agent_id']
        if observed_payload.get('_hook_cursor_child_result'):
            data['_hook_cursor_child_result'] = observed_payload['_hook_cursor_child_result']
        if canonical_event.event_id_source != "provider":
            # Content equality is not callback identity. Generate once at observation,
            # then persist it with the record for replay.
            data['_hook_event_id'] = 'hook:' + str(_runtime.new_uuid())
        if _runtime._operation_failed(event_name, {key: value for key, value in original_data.items() if not key.startswith('_')}):
            data['_hook_failure_observed'] = True
        data['_hook_observed_time_ns'] = observed_time_ns
        event_ns = input_data.get('timestamp_ns')
        if type(event_ns) is int and event_ns > 0:
            data['_hook_event_time_ns'] = event_ns
        else:
            data['_hook_event_time_ns'] = observed_time_ns
        selected_facts = data.get('_payload_facts', {})
        data['_payload_facts'] = {**selected_facts, **observed_payload.get('_payload_facts', {})}
        if _runtime._CAPTURE_POLICY.content_enabled and (_runtime._CAPTURE_POLICY.exclude or _runtime._CAPTURE_POLICY.mode == 'selected_content'):
            # Compare selection before masking; redaction is a permitted transform,
            # whereas an excluded argument/result must not claim to be complete.
            selected = selected_facts
            if _runtime._CAPTURE_POLICY.mask and not input_unchanged:
                selected = replace(_runtime._CAPTURE_POLICY, mask=False).filter(input_data)
                selected = adapter.parse(raw_event, {key: value for key, value in selected.items() if not key.startswith('_')},
                                         session_ctx=initial_session_ctx).to_lifecycle_data().get('_payload_facts', {})
            omitted = [label for label, facts in data['_payload_facts'].items()
                       if facts.get('fingerprint.sha256') != selected.get(label, {}).get('fingerprint.sha256')]
            if omitted:
                data['_canonical_dropped_fields'] = 1
                data['_canonical_incomplete_payloads'] = omitted
        for label, facts in data['_payload_facts'].items():
            data[f'{label}_length'] = facts['length']
            data[f'{label}_sha256'] = facts['sha256']
        records = data.setdefault("_conversation_records", [])
        retained = {record['kind']: record for record in records}
        for record in observed.conversation:
            facts = {'kind': record.kind, 'role': record.role, 'length': record.length,
                     'bytes': record.bytes, 'sha256': record.sha256}
            if record.kind in retained:
                retained[record.kind].update(facts)
            else:
                records.append(facts)
        data["_hook_attributes"] = _runtime._CAPTURE_POLICY.attributes(captured_payload)
        if _safe_bool(_runtime.getenv("IDE_OTEL_ENABLE_LOGS", "false")):
            log_size = len(json.dumps(captured_payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
            limit = _runtime._CAPTURE_POLICY.max_log_body_bytes
            if limit is not None and log_size > limit:
                data['_hook_log_body'] = {'o11y.body.omitted_reason': 'max_body_bytes', 'o11y.body.bytes': log_size}
            else:
                data['_hook_log_body'] = captured_payload
        data = bound_runtime_payload(data, _runtime._CAPTURE_POLICY)
        sk = None if data.get('_hook_unresolved_session_owner') else _session_key(data)
        session_ctx = initial_session_ctx if sk == initial_session_key else _runtime._load_session_context(sk)
        closed_observation = False
        if sk:
            session_ctx, closed_observation = _runtime._prepare_session_observation(sk, ide, event_name, data, session_ctx)
        end_owner = dict(session_ctx) if session_ctx and event_name in _SESSION_END_EVENTS else None
        async_decision = None
        batch_end_decision = None
        generation_terminal = event_name in _GENERATION_END_EVENTS and not data.get('_hook_generation_pending')
        if sk and session_ctx is not None and not closed_observation:
            session_ctx = _runtime._resume_session_context(sk, data, ide, event_name, expected_context=session_ctx)
        if sk and session_ctx is None and event_name not in _SESSION_START_EVENTS:
            session_ctx = _runtime._create_session_context(sk, data, ide)
        if sk and ide == 'cursor' and not closed_observation:
            session_ctx = _runtime._apply_cursor_subagent_binding(sk, session_ctx)
        observation_owner = dict(session_ctx) if session_ctx else None
        if sk and event_name in _SESSION_START_EVENTS and not closed_observation:
            session_ctx, start_observation = _runtime._observe_session_start(sk, data, ide, expected_context=observation_owner)
            closed_observation = bool(getattr(start_observation, 'data', {}).get('_hook_closed_observation'))
        agent_engine = _resolved_agent_engine(data, session_ctx, ide=ide)
        model = _first_present(data, ("request_model", "model", "model_name"))
        if sk and not closed_observation:
            def update_observations(latest: dict) -> None:
                if observation_owner and _runtime._execution_owner(latest) != _runtime._execution_owner(observation_owner):
                    return
                latest['observation_revision'] = latest.get('observation_revision', 0) + 1
                if ide == 'cursor':
                    latest['last_event_time_ns'] = max(latest.get('last_event_time_ns', 0), data['_hook_event_time_ns'])
                _runtime.models.prune(latest, observed_time_ns, _runtime._state_ttl_seconds())
                if agent_engine and agent_engine != ide:
                    latest["agent_engine"] = agent_engine
                    latest["agent_engine_confirmed"] = True
                if isinstance(model, str) and model:
                    _runtime.models.remember(latest, data)
                # Resolve before releasing this observation's ownership lock: a
                # later callback must not supply identity to an earlier operation.
                if event_name not in _GENERATION_START_EVENTS:
                    data.update(_runtime.models.freeze(data, latest))

            updated, _ = _runtime._update_session_context(sk, update_observations)
            if updated and (not observation_owner or _runtime._execution_owner(updated) == _runtime._execution_owner(observation_owner)):
                session_ctx = updated
        elif event_name not in _GENERATION_START_EVENTS:
            data = _runtime.models.freeze(data, session_ctx)
        if not closed_observation:
            session_ctx = _runtime._maybe_bind_session_to_upstream_context(sk, session_ctx, data)
            session_ctx = _runtime._maybe_enrich_session_context(sk, session_ctx, data)

        if _safe_bool(_runtime.getenv("IDE_OTEL_LOG_EVENTS", "")):
            _runtime._LOGGER.info(
                "Hook: %s (raw=%s) | ide=%s | python=%s",
                event_name, raw_event, ide, sys.executable,
            )

        if sk is None:
            try:
                _runtime._queue_standalone_observation(ide, event_name, data)
            except OSError as exc:
                _runtime._LOGGER.warning('Callback persistence failed (%s)', type(exc).__name__)
                _runtime._emit_stdout_response(event_name, ide, data)
                return 0

        # Fast path for buffered batch events (no span emission yet):
        # avoid loading OpenTelemetry SDK for events that only append to batch files.
        if _runtime._batch_enabled() and not closed_observation and sk:
            if event_name in _SESSION_START_EVENTS:
                _runtime._emit_stdout_response(event_name, ide, data)
                return 0

            child_terminal = generation_terminal and _runtime._active_agent_generation(session_ctx or {}, event_name, data)
            if sk and (child_terminal or not generation_terminal and event_name not in _SESSION_END_EVENTS):
                buffered = _runtime._buffer_session_event(sk, event_name, data, ide, expected_context=observation_owner)
                closed_observation = bool(buffered.data.get('_hook_closed_observation'))
                if not closed_observation and not buffered.data.get('_batch_async_scope'):
                    _runtime._emit_stdout_response(event_name, ide, data)
                    return 0
                async_decision = None if closed_observation else buffered
                data = buffered.data
            elif sk and generation_terminal:
                batch_end_decision = _runtime._buffer_generation_end(sk, event_name, data, ide, expected_context=observation_owner)
                closed_observation = bool(batch_end_decision.data.get('_hook_closed_observation'))
            elif sk and event_name in _SESSION_END_EVENTS:
                closed_observation = not _runtime._journal_session_end(sk, event_name, data, session_ctx=end_owner, ide=ide)

        try:
            initialized = _runtime._init_tracing(
                ide,
                client_name=_resolve_client_name(ide, data=data, agent_engine=agent_engine, session_ctx=session_ctx),
                resource_attributes=_runtime._collect_repository_attributes(data, session_ctx=session_ctx),
            )
        except Exception as exc:
            # Invalid exporters must not consume the harness protocol response.
            _runtime._LOGGER.warning('Telemetry initialization failed (%s)', type(exc).__name__)
            initialized = False
        if not initialized:
            _runtime._emit_stdout_response(event_name, ide, data)
            return 0

        tracer = _runtime.trace.get_tracer("ide-hooks", _runtime._hook_distro_attributes().get("telemetry.distro.version"))
        # Codex only allows up to three seconds for these callbacks. Spend that
        # budget on the current session, leaving stale maintenance to other hooks.
        if not (ide == "codex" and event_name in {"SessionEnd", "Interrupt"}):
            _runtime._flush_stale_sessions(tracer)

        if _runtime._local_spans_enabled():
            _runtime._enable_file_exporter(
                _runtime._local_span_path(sk),
                expected_session_key=sk,
                standalone_only=sk is None,
            )

        try:
            _runtime._drain_closed_session_observations(tracer, ide)
            if sk is None:
                _runtime._emit_stdout_response(event_name, ide, data)
                return 0
            if closed_observation:
                _runtime._emit_stdout_response(event_name, ide, data)
                return 0
            # ── Batch mode: session-level trace hierarchy ──
            if _runtime._batch_enabled():

                if async_decision:
                    if async_decision.duplicate:
                        data['_replay_only'] = True
                    _runtime._emit_streaming_event(tracer, sk, event_name, data, ide, async_decision.generation_key)
                    _runtime._emit_stdout_response(event_name, ide, data)
                    return 0

                # SessionStart: create session context
                if event_name in _SESSION_START_EVENTS:
                    if sk:
                        session_ctx = _runtime._create_session_context(sk, data, ide)
                    _runtime._emit_stdout_response(event_name, ide, data)
                    return 0

                # Stop: flush generation
                if generation_terminal:
                    decision = batch_end_decision
                    gen_key = decision.generation_key if decision else None
                    session_ctx = _runtime._load_session_context(sk)
                    if gen_key and _runtime._flush_generation(tracer, gen_key, session_ctx, ide):
                        memory = session_ctx.get("memory") if session_ctx else None
                        _runtime._complete_generation_state(sk, gen_key, memory=memory)
                    _runtime._emit_stdout_response(event_name, ide, data)
                    return 0

                # SessionEnd: emit session root span, clean up
                if event_name in _SESSION_END_EVENTS:
                    if sk:
                        _runtime._finalize_session(tracer, sk, end_owner, ide, end_data=data)
                    _runtime._emit_stdout_response(event_name, ide, data)
                    return 0

                _runtime._emit_stdout_response(event_name, ide, data)
                return 0

            # ── Streaming mode: emit spans immediately ──
            # Create session context on SessionStart even in streaming mode
            if event_name in _SESSION_START_EVENTS and sk:
                # The observed callback is durably journaled even when a prompt
                # created the context first; the root export emits it once.
                _runtime._emit_stdout_response(event_name, ide, data)
                return 0

            if event_name in _SESSION_END_EVENTS and sk and not session_ctx:
                _runtime._emit_stdout_response(event_name, ide, data)
                return 0

            streaming_decision = None
            if sk and event_name not in _SESSION_START_EVENTS and event_name not in _SESSION_END_EVENTS:
                streaming_decision = _runtime._prepare_streaming_session_event(sk, event_name, data, ide,
                                                                      expected_context=observation_owner)
                if streaming_decision.data.get('_hook_closed_observation'):
                    _runtime._drain_closed_session_observations(tracer, ide)
                    _runtime._emit_stdout_response(event_name, ide, data)
                    return 0
                if streaming_decision.duplicate:
                    if not (session_ctx or {}).get('stream_outbox'):
                        _runtime._emit_stdout_response(event_name, ide, streaming_decision.data)
                        return 0
                    streaming_decision.data['_replay_only'] = True
                data = streaming_decision.data
                if data.get('_hook_deferred_callback'):
                    _runtime._emit_stdout_response(event_name, ide, data)
                    return 0
                session_ctx = _runtime._load_session_context(sk) or session_ctx
                if streaming_decision.correlated:
                    data = dict(data)
                    data["_mcp_correlated_evidence"] = True

            if sk and event_name in _SESSION_END_EVENTS:
                if not _runtime._journal_session_end(sk, event_name, data, session_ctx=end_owner, ide=ide):
                    _runtime._drain_closed_session_observations(tracer, ide)
                    _runtime._emit_stdout_response(event_name, ide, data)
                    return 0
                _runtime._finalize_session(tracer, sk, end_owner, ide, end_data=data)
                _runtime._emit_stdout_response(event_name, ide, data)
                return 0

            if sk:
                if not _runtime._emit_streaming_event(tracer, sk, event_name, data, ide,
                                             streaming_decision.generation_key if streaming_decision else None):
                    _runtime._emit_stdout_response(event_name, ide, data)
                    return 0
            if (
                generation_terminal
                and sk
                and streaming_decision
                and streaming_decision.generation_key
                and not data.get('_hook_agent_branch')
            ):
                _runtime._complete_generation_state(sk, streaming_decision.generation_key)

            # Flush in streaming mode to ensure spans are exported
            _runtime._force_flush_provider()

        except Exception as exc:
            if _runtime.trace is not None and _runtime.Status is not None:
                cur = _runtime.trace.get_current_span()
                if cur is not None:
                    cur.record_exception(exc)
                    cur.set_status(_runtime.Status(_runtime.StatusCode.ERROR, str(exc)))
            _runtime._LOGGER.exception("Hook failure: %s", exc)

        _runtime._emit_stdout_response(event_name, ide, data)
        return 0

