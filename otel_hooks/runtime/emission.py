"""Instance-owned OpenTelemetry emission; importing this module does not load the SDK.

The caller commits export identities before emission and owns durable acknowledgment.
This boundary reports trace and optional-log results separately.
"""
from collections.abc import Mapping
import contextlib
import contextvars
from dataclasses import dataclass, field
import importlib
import importlib.metadata
import ipaddress
import json
import logging
import os
import sys
from pathlib import Path
import re
import threading
import time
from types import MappingProxyType, SimpleNamespace
from urllib.parse import unquote, urlparse

from ..serialization import CallbackLogTimeMixin, _span_to_dict, get_logging_handler
from ..timing import PersistedIdGenerator, export_identity


_LOGGER = logging.getLogger(__name__)
_MISSING = object()


class _NoAmbientAuth:
    def __call__(self, request):
        return request


class _ExplicitHeaders(dict):
    # SDK exporters use truthiness to select process-environment fallbacks.
    def __bool__(self):
        return True


def _proxy_settings(environment, endpoint):
    from urllib.request import proxy_bypass_environment
    proxies = {}
    for name, value in environment.items():
        lower = name.lower()
        if value and lower.endswith('_proxy'):
            proxies[lower[:-6]] = value
    if 'REQUEST_METHOD' in environment:
        proxies.pop('http', None)
    for name, value in environment.items():
        if name.endswith('_proxy'):
            if value:
                proxies[name.lower()[:-6]] = value
            else:
                proxies.pop(name.lower()[:-6], None)
    parsed = urlparse(endpoint)
    hostname = parsed.hostname
    if hostname is None:
        return {}
    bypass = proxies.get('no', '')
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    for pattern in bypass.replace(' ', '').split(','):
        if not pattern:
            continue
        if isinstance(address, ipaddress.IPv4Address):
            try:
                if '/' in pattern and address in ipaddress.IPv4Network(pattern, strict=False):
                    return {}
            except ValueError:
                pass
            if hostname == pattern:
                return {}
        else:
            host = pattern.lstrip('.')
            host_with_port = hostname + (f':{parsed.port}' if parsed.port else '')
            if hostname == host or host_with_port == host:
                return {}
            suffix = '.' + host
            if hostname.endswith(suffix) or host_with_port.endswith(suffix):
                return {}
    if proxy_bypass_environment(parsed.netloc, {'no': bypass}):
        return {}
    return {key: value for key, value in proxies.items() if key != 'no'}


def _freeze(value):
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value):
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class SpanLink:
    trace_id: str
    span_id: str
    attributes: Mapping = field(default_factory=dict)
    trace_flags: int = 1
    tracestate: str | None = None
    is_remote: bool = False

    def __post_init__(self):
        object.__setattr__(self, 'attributes', _freeze(self.attributes))


@dataclass(frozen=True, slots=True)
class SpanRecord:
    name: str
    trace_id: str
    span_id: str
    start_time_ns: int
    end_time_ns: int
    parent_span_id: str | None = None
    parent_trace_id: str | None = None
    attributes: Mapping = field(default_factory=dict)
    links: tuple[SpanLink, ...] = ()
    trace_flags: int = 1
    tracestate: str | None = None
    error: bool = False
    event_name: str | None = None
    log_body: object = field(default=_MISSING, repr=False)
    log_attributes: Mapping = field(default_factory=dict)
    standalone_file: str | None = None
    parent_is_remote: bool | None = None

    def __post_init__(self):
        object.__setattr__(self, 'attributes', _freeze(self.attributes))
        object.__setattr__(self, 'links', tuple(self.links))
        object.__setattr__(self, 'log_attributes', _freeze(self.log_attributes))
        if self.log_body is not _MISSING:
            object.__setattr__(self, 'log_body', _freeze(self.log_body))


@dataclass(frozen=True, slots=True)
class ExportSnapshot:
    records: tuple[SpanRecord, ...]
    resource_attributes: Mapping = field(default_factory=dict)
    scope_name: str = 'ide-hooks'
    scope_version: str | None = None

    def __post_init__(self):
        object.__setattr__(self, 'records', tuple(self.records))
        object.__setattr__(self, 'resource_attributes', _freeze(self.resource_attributes))


@dataclass(frozen=True, slots=True)
class SpanContextFacts:
    trace_id: str
    span_id: str
    trace_flags: int
    tracestate: str | None = None


@dataclass(frozen=True, slots=True)
class DeliveryReceipt:
    attempted_span_ids: tuple[str, ...]
    traces_accepted: bool
    logs_accepted: bool
    initialized: bool = True
    exported_span_ids: tuple[str, ...] = ()
    sampled_out_span_ids: tuple[str, ...] = ()
    suppressed_span_ids: tuple[str, ...] = ()
    span_contexts: Mapping[str, SpanContextFacts] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, 'span_contexts', MappingProxyType(dict(self.span_contexts)))


class _TrackingSampler:
    def __init__(self, runtime, delegate):
        self.runtime, self.delegate = runtime, delegate

    def should_sample(self, *args, **kwargs):
        result = self.delegate.should_sample(*args, **kwargs)
        key = self.runtime._sampling_identity.get()
        if key is not None and not result.decision.is_sampled():
            with self.runtime._delivery_lock:
                self.runtime._sampling_drops.add(key)
        return result

    def get_description(self):
        return self.delegate.get_description()


class TraceApi:
    """Compatibility-shaped trace operations with an instance-local provider."""
    def __init__(self, runtime):
        self.runtime = runtime

    def set_tracer_provider(self, provider):
        self.runtime._adopt_provider(provider)

    def get_tracer_provider(self):
        return self.runtime.tracer_provider

    def get_tracer(self, name, version=None):
        provider = self.runtime.tracer_provider
        return provider.get_tracer(name, version) if provider is not None else None

    def get_current_span(self):
        return self.runtime.sdk.trace.get_current_span() if self.runtime.loaded else None

    def set_span_in_context(self, span):
        return self.runtime.sdk.trace.set_span_in_context(span) if self.runtime.loaded else None


class _DiagnosticExporter:
    def __init__(self, runtime, delegate, signal):
        self.runtime, self.delegate, self.signal = runtime, delegate, signal

    def export(self, records):
        try:
            result = self.delegate.export(records)
            success = getattr(result, 'name', None) == 'SUCCESS' or result == 0
            if not success:
                self.runtime.failures.add(self.signal)
            elif self.signal == 'traces':
                self.runtime._record_exported(self, records)
            self.runtime.record_health(self.signal, success)
            return result
        except Exception as error:
            self.runtime.failures.add(self.signal)
            self.runtime.record_health(self.signal, False, error)
            raise

    def force_flush(self, *args, **kwargs):
        try:
            result = self.delegate.force_flush(*args, **kwargs)
            self.runtime.record_health(self.signal, result is not False)
            return result
        except Exception as error:
            self.runtime.failures.add(self.signal)
            self.runtime.record_health(self.signal, False, error)
            raise

    def shutdown(self, *args, **kwargs):
        return self.delegate.shutdown(*args, **kwargs)


class _FileSpanExporter:
    def __init__(self, runtime, path, expected_session_key=None, *, standalone_only=False):
        self.runtime, self.path = runtime, path
        self.expected_session_key, self.standalone_only = expected_session_key, standalone_only
        name = re.sub(r'[^A-Za-z0-9_.-]+', '_', os.path.basename(path))
        self.lock_path = os.path.join(str(runtime.paths.lock_dir), f'file_exporter_{name}.lock')

    def export(self, spans):
        written = []
        try:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            with self.runtime.acquire_lock(self.lock_path):
                with open(self.path, 'a', encoding='utf-8') as output:
                    for span in spans:
                        identity = self.runtime.standalone_identity.get()
                        current = (self.path, span.context.trace_id, span.context.span_id)
                        if self.standalone_only and identity != current:
                            continue
                        if self.expected_session_key is not None:
                            if identity and identity[1:] == current[1:]:
                                continue
                            if (span.attributes or {}).get('o11y.client.session_id') != self.expected_session_key:
                                continue
                        output.write(json.dumps(_span_to_dict(span), ensure_ascii=True, default=str) + '\n')
                        written.append((span.context.trace_id, span.context.span_id))
            with self.runtime._delivery_lock:
                self.runtime._file_writes.update(written)
            return self.runtime.sdk.SpanExportResult.SUCCESS
        except (OSError, TimeoutError) as error:
            self.runtime.record_health('traces', False, error)
            self.runtime.failures.add('traces')
            return self.runtime.sdk.SpanExportResult.FAILURE

    def force_flush(self, timeout_millis=30000):
        return True

    def shutdown(self):
        pass


class TelemetryRuntime:
    """Lazy SDK state owned by one application, independent of SDK globals."""
    def __init__(self, settings, paths, budget, health_sink=None, *, clock=time,
                 id_generator=None, lock_provider=None):
        self.settings, self.paths, self.budget = settings, paths, budget
        self.environment = dict(settings.environment)
        self.policy = settings.capture_policy
        self.clock = clock
        self.health_sink = health_sink
        self.id_generator = id_generator or PersistedIdGenerator()
        self.lock_provider = lock_provider
        self.tracer_provider = self.logger_provider = self.log_handler = None
        self.loaded = False
        self._local_meter_provider = None
        try:
            self.distro_version = importlib.metadata.version('opentelemetry-hooks')
        except importlib.metadata.PackageNotFoundError:
            self.distro_version = None
        self.sdk = SimpleNamespace()
        self.trace = TraceApi(self)
        self.failures = set()
        self._delivery_lock = threading.Lock()
        self._exported_by_target = {}
        self._file_writes = set()
        self._sampling_drops = set()
        self._sampling_identity = contextvars.ContextVar(f'sampling_identity_{id(self)}', default=None)
        self.file_exporter_paths = set()
        self.console_exporter_registered = False
        self.standalone_identity = contextvars.ContextVar(f'standalone_file_{id(self)}', default=None)

    def load(self):
        if self.loaded:
            return True
        try:
            trace = importlib.import_module('opentelemetry.trace')
            export = importlib.import_module('opentelemetry.sdk.trace.export')
        except ImportError:
            return False
        self.sdk = SimpleNamespace(trace=trace, Context=importlib.import_module('opentelemetry.context').Context,
                                   SpanExportResult=export.SpanExportResult,
                                   **{name: getattr(trace, name) for name in (
                                       'NonRecordingSpan', 'Link', 'SpanContext', 'SpanKind', 'Status',
                                       'StatusCode', 'TraceFlags', 'TraceState', 'use_span')})
        self.loaded = True
        return True

    def _meter(self):
        if self._local_meter_provider is None:
            from opentelemetry.metrics import NoOpMeterProvider
            self._local_meter_provider = NoOpMeterProvider()
        return self._local_meter_provider

    @property
    def sdk_disabled(self):
        return str(self.environment.get('OTEL_SDK_DISABLED', '')).lower().strip() == 'true'

    def _record_exported(self, target, records):
        keys = {(span.context.trace_id, span.context.span_id) for span in records if getattr(span, 'context', None)}
        with self._delivery_lock:
            self._exported_by_target.setdefault(target, set()).update(keys)

    def _adopt_provider(self, provider):
        self.tracer_provider = provider
        if hasattr(provider, '_disabled'):
            provider._disabled = self.sdk_disabled
        if hasattr(provider, '_meter_provider') and provider._meter_provider is None:
            provider._meter_provider = self._meter()
        sampler = getattr(provider, 'sampler', None)
        if sampler is not None and not (isinstance(sampler, _TrackingSampler) and sampler.runtime is self):
            sampler = _TrackingSampler(self, sampler)
            provider.sampler = sampler
            for tracer in getattr(provider, '_tracers', {}).values():
                tracer.sampler = sampler
        return self._instrument_processors(provider)

    def _instrument_processors(self, provider):
        targets = set()
        def visit(processor):
            for child in getattr(processor, '_span_processors', ()):
                visit(child)
            batch = getattr(processor, '_batch_processor', None)
            owner, attribute = (batch, '_exporter') if batch is not None else (processor, 'span_exporter')
            exporter = getattr(owner, attribute, None)
            if exporter is None or isinstance(exporter, _FileSpanExporter) or type(exporter).__name__ == 'ConsoleSpanExporter':
                return
            if not (isinstance(exporter, _DiagnosticExporter) and exporter.runtime is self):
                exporter = self.decorate_exporter(exporter, 'traces')
                setattr(owner, attribute, exporter)
            if exporter.signal == 'traces':
                targets.add(exporter)
        visit(getattr(provider, '_active_span_processor', None))
        return targets

    def record_health(self, signal, success, error=None):
        if self.health_sink is not None:
            try:
                self.health_sink(signal, success, error)
            except (OSError, TimeoutError):
                pass

    def decorate_exporter(self, exporter, signal):
        return _DiagnosticExporter(self, exporter, signal)

    def _boolean(self, name, default=''):
        return str(self.environment.get(name, default)).lower() in ('1', 'true', 'yes', 'on')

    def _number(self, name, default, *, integral=False):
        try:
            return int(self.environment.get(name, default)) if integral else float(self.environment.get(name, default))
        except (TypeError, ValueError):
            return default

    def _headers(self, signal, protocol='grpc'):
        def parse(raw):
            result = {}
            for pair in raw.split(','):
                if '=' in pair:
                    key, value = pair.split('=', 1)
                    if key.strip():
                        result[key.strip()] = unquote(value.strip())
            return result
        common = parse(self.environment.get('OTEL_EXPORTER_OTLP_HEADERS', ''))
        signal_headers = parse(self.environment.get('OTEL_EXPORTER_OTLP_' + signal.upper() + '_HEADERS', ''))
        if protocol == 'grpc':
            return common or signal_headers
        merged = {key.lower(): value for key, value in signal_headers.items()}
        merged.update({key.lower(): value for key, value in common.items()})
        return merged

    def _resource(self, attributes):
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.version import __version__ as sdk_version
        # Resource.create runs process-global detectors. The application already
        # resolved configured resource fields into this instance's attributes.
        defaults = {'telemetry.sdk.language': 'python', 'telemetry.sdk.name': 'opentelemetry',
                    'telemetry.sdk.version': sdk_version}
        # The SDK's default instance detector is process-scoped and does not
        # consult environment settings. Keep its stable identity without running
        # environment-based detectors against another application's settings.
        from opentelemetry.sdk import resources
        detector = getattr(resources, 'ServiceInstanceIdResourceDetector', None)
        if detector is not None:
            defaults.update(detector().detect().attributes)
        configured = {}
        for pair in self.environment.get('OTEL_RESOURCE_ATTRIBUTES', '').split(','):
            if '=' in pair:
                key, value = pair.split('=', 1)
                if key.strip():
                    configured[key.strip()] = unquote(value.strip())
        if self.environment.get('OTEL_SERVICE_NAME'):
            configured['service.name'] = self.environment['OTEL_SERVICE_NAME']
        merged = {**defaults, **configured, **attributes}
        if not merged.get('service.name'):
            merged['service.name'] = 'unknown_service:' + os.path.basename(sys.executable)
        return Resource(merged)

    def _sampler(self):
        from opentelemetry.sdk.trace import sampling
        name = self.environment.get('OTEL_TRACES_SAMPLER', 'parentbased_always_on').lower()
        simple = {'always_on': sampling.ALWAYS_ON, 'always_off': sampling.ALWAYS_OFF,
                  'parentbased_always_on': sampling.ParentBased(sampling.ALWAYS_ON),
                  'parentbased_always_off': sampling.ParentBased(sampling.ALWAYS_OFF)}
        if name in simple:
            return simple[name]
        if name in ('traceidratio', 'parentbased_traceidratio'):
            ratio = self._number('OTEL_TRACES_SAMPLER_ARG', 1.0)
            if not 0 <= ratio <= 1:
                ratio = 1.0
            sampler = sampling.TraceIdRatioBased(ratio)
            return sampling.ParentBased(sampler) if name.startswith('parentbased') else sampler
        return sampling.ParentBased(sampling.ALWAYS_ON)

    def _limit(self, name, default):
        value = self.environment.get(name)
        if value is None:
            return default
        return -1 if str(value).strip().lower() == 'unset' else int(value)

    def _span_limits(self):
        from opentelemetry.sdk.trace import SpanLimits
        count = self._limit('OTEL_ATTRIBUTE_COUNT_LIMIT', 128)
        fallback_count = 128 if count == SpanLimits.UNSET else count
        length = self._limit('OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT', SpanLimits.UNSET)
        return SpanLimits(max_attributes=count,
                          max_events=self._limit('OTEL_SPAN_EVENT_COUNT_LIMIT', 128),
                          max_links=self._limit('OTEL_SPAN_LINK_COUNT_LIMIT', 128),
                          max_span_attributes=self._limit('OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT', fallback_count),
                          max_event_attributes=self._limit('OTEL_EVENT_ATTRIBUTE_COUNT_LIMIT', fallback_count),
                          max_link_attributes=self._limit('OTEL_LINK_ATTRIBUTE_COUNT_LIMIT', fallback_count),
                          max_attribute_length=length,
                          max_span_attribute_length=self._limit('OTEL_SPAN_ATTRIBUTE_VALUE_LENGTH_LIMIT', length))

    def _log_limits(self):
        from opentelemetry.sdk._logs import LogRecordLimits
        count = self._limit('OTEL_ATTRIBUTE_COUNT_LIMIT', 128)
        fallback_count = 128 if count == LogRecordLimits.UNSET else count
        length = self._limit('OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT', LogRecordLimits.UNSET)
        return LogRecordLimits(max_attributes=count, max_attribute_length=length,
            max_log_record_attributes=self._limit('OTEL_LOGRECORD_ATTRIBUTE_COUNT_LIMIT', fallback_count),
            max_log_record_attribute_length=self._limit('OTEL_LOGRECORD_ATTRIBUTE_VALUE_LENGTH_LIMIT', length))

    def _processor_options(self, signal):
        prefix = 'OTEL_BSP_' if signal == 'traces' else 'OTEL_BLRP_'
        return {'max_queue_size': self._number(prefix + 'MAX_QUEUE_SIZE', 2048, integral=True),
                'schedule_delay_millis': self._number(prefix + 'SCHEDULE_DELAY', 5000 if signal == 'traces' else 1000),
                'max_export_batch_size': self._number(prefix + 'MAX_EXPORT_BATCH_SIZE', 512, integral=True),
                'export_timeout_millis': self._number(prefix + 'EXPORT_TIMEOUT', 30000)}

    def _endpoint(self, signal, protocol):
        common = self.environment.get('OTEL_EXPORTER_OTLP_ENDPOINT')
        if signal == 'logs':
            explicit = self.environment.get('OTEL_EXPORTER_OTLP_LOGS_ENDPOINT')
            if explicit:
                return explicit
            if common and common.endswith('/v1/traces'):
                return common.rsplit('/v1/traces', 1)[0] + '/v1/logs'
        if common:
            return common
        explicit = self.environment.get('OTEL_EXPORTER_OTLP_' + signal.upper() + '_ENDPOINT')
        if explicit:
            return explicit
        return 'localhost:4317' if protocol == 'grpc' else f'http://localhost:4318/v1/{signal}'

    def _exporter(self, signal, protocol):
        suffix = 'trace_exporter' if signal == 'traces' else '_log_exporter'
        name = 'OTLPSpanExporter' if signal == 'traces' else 'OTLPLogExporter'
        protocol_path = 'grpc' if protocol == 'grpc' else 'http'
        module = importlib.import_module(f'opentelemetry.exporter.otlp.proto.{protocol_path}.{suffix}')
        kwargs = {'endpoint': self._endpoint(signal, protocol),
                  'headers': _ExplicitHeaders(self._headers(signal, protocol)), 'meter_provider': self._meter()}
        timeout_name = 'OTEL_EXPORTER_OTLP_' + signal.upper() + '_TIMEOUT'
        kwargs['timeout'] = self._number(timeout_name,
            self._number('OTEL_EXPORTER_OTLP_TIMEOUT', 10))
        option = 'OTEL_EXPORTER_OTLP_' + signal.upper() + '_'
        compression = self.environment.get(option + 'COMPRESSION',
                                           self.environment.get('OTEL_EXPORTER_OTLP_COMPRESSION', 'none'))
        if protocol == 'grpc':
            import grpc
            kwargs['insecure'] = self._boolean('OTEL_EXPORTER_OTLP_INSECURE', 'true')
            kwargs['compression'] = {'none': grpc.Compression.NoCompression,
                                     'gzip': grpc.Compression.Gzip, 'deflate': grpc.Compression.Deflate}[compression]
            if not kwargs['insecure'] or kwargs['endpoint'].startswith('https:'):
                certificate = self.environment.get(option + 'CERTIFICATE', self.environment.get('OTEL_EXPORTER_OTLP_CERTIFICATE'))
                client_key = self.environment.get(option + 'CLIENT_KEY', self.environment.get('OTEL_EXPORTER_OTLP_CLIENT_KEY'))
                client_cert = self.environment.get(option + 'CLIENT_CERTIFICATE', self.environment.get('OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE'))
                kwargs['credentials'] = grpc.ssl_channel_credentials(
                    Path(certificate).read_bytes() if certificate else None,
                    Path(client_key).read_bytes() if client_key else None,
                    Path(client_cert).read_bytes() if client_cert else None)
        else:
            from opentelemetry.exporter.otlp.proto.http import Compression
            from opentelemetry.exporter.http.transport._requests import RequestsHTTPTransport
            import requests
            kwargs['compression'] = Compression(compression)
            certificate = self.environment.get(option + 'CERTIFICATE', self.environment.get('OTEL_EXPORTER_OTLP_CERTIFICATE'))
            client_key = self.environment.get(option + 'CLIENT_KEY', self.environment.get('OTEL_EXPORTER_OTLP_CLIENT_KEY'))
            client_cert = self.environment.get(option + 'CLIENT_CERTIFICATE', self.environment.get('OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE'))
            cert = (client_cert, client_key) if client_cert and client_key else client_cert
            session = requests.Session()
            session.trust_env = False
            session.auth = _NoAmbientAuth()
            session.proxies = _proxy_settings(self.environment, kwargs['endpoint'])
            verify = certificate or self.environment.get('REQUESTS_CA_BUNDLE') or self.environment.get('CURL_CA_BUNDLE') or True
            kwargs['_transport'] = RequestsHTTPTransport(verify=verify, cert=cert, session=session)
        exporter = getattr(module, name)(**kwargs)
        if protocol != 'grpc':
            # HTTP SDK constructors merge process headers even when headers are
            # explicitly supplied. Replace only this exporter's final headers.
            from opentelemetry.exporter.otlp.proto.http._common import _OTLP_HTTP_HEADERS
            headers = {key.lower(): value for key, value in _OTLP_HTTP_HEADERS.items()}
            headers.update({key.lower(): value for key, value in self._headers(signal, protocol).items()})
            if compression != 'none' and 'content-encoding' not in headers:
                headers['content-encoding'] = compression
            exporter._client._headers = headers
        return self.decorate_exporter(exporter, signal)

    def initialize(self, resource_attrs, disable_batch=False):
        if self.tracer_provider is not None:
            return True
        if not self.load():
            return False
        try:
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
            provider = TracerProvider(resource=self._resource(resource_attrs), id_generator=self.id_generator,
                                      sampler=self._sampler(), span_limits=self._span_limits(),
                                      shutdown_on_exit=getattr(self.budget, 'deadline', None) is None,
                                      meter_provider=self._meter())
            provider._disabled = self.sdk_disabled
            local_value = self.environment.get('IDE_OTEL_LOCAL_SPANS') or self.environment.get('IDE_OTEL_LOCAL_TRACE_SAVING')
            local = (str(local_value).lower() in ('1', 'true', 'yes', 'on') if local_value
                     else self._boolean('IDE_OTEL_BATCH_ON_STOP'))
            if not self.sdk_disabled and (self.environment.get('OTEL_EXPORTER_OTLP_ENDPOINT') or not local):
                protocol = self.environment.get('OTEL_EXPORTER_OTLP_PROTOCOL', 'grpc').lower()
                try:
                    exporter = self._exporter('traces', protocol)
                except ImportError:
                    if protocol != 'grpc':
                        raise
                    exporter = self._exporter('traces', 'http/protobuf')
                processor = (SimpleSpanProcessor(exporter, meter_provider=self._meter()) if disable_batch and getattr(self.budget, 'deadline', None) is None
                             else BatchSpanProcessor(exporter, **self._processor_options('traces'), meter_provider=self._meter()))
                provider.add_span_processor(processor)
            self._adopt_provider(provider)
            return True
        except (ImportError, KeyError, ValueError, OSError):
            return False

    def use_logger_provider(self, provider):
        LoggingHandler = get_logging_handler()
        runtime = self
        class CallbackLoggingHandler(CallbackLogTimeMixin, LoggingHandler):
            def emit(self, record):
                translated = self._translate(record)
                runtime.logger_provider.get_logger(record.name, version=runtime.distro_version).emit(translated)
        provider._disabled = self.sdk_disabled
        handler = CallbackLoggingHandler(level=logging.DEBUG, logger_provider=provider)
        self.logger_provider = provider
        self.log_handler = handler

    def initialize_logs(self, resource_attrs, disable_batch=False):
        if self.logger_provider is not None:
            return True
        provider, exporter = None, None
        try:
            get_logging_handler()  # Resolve optional bridge before allocating workers.
            from opentelemetry.sdk._logs import LoggerProvider
            from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, SimpleLogRecordProcessor
            protocol = self.environment.get('OTEL_EXPORTER_OTLP_PROTOCOL', 'grpc').lower()
            if not self.sdk_disabled:
                try:
                    exporter = self._exporter('logs', protocol)
                except ImportError:
                    if protocol != 'grpc':
                        raise
                    exporter = self._exporter('logs', 'http/protobuf')
            provider = LoggerProvider(resource=self._resource(resource_attrs),
                                      shutdown_on_exit=getattr(self.budget, 'deadline', None) is None,
                                      log_record_limits=self._log_limits(), meter_provider=self._meter())
            provider._disabled = self.sdk_disabled
            if exporter is not None:
                processor = (SimpleLogRecordProcessor(exporter, meter_provider=self._meter()) if disable_batch and getattr(self.budget, 'deadline', None) is None
                             else BatchLogRecordProcessor(exporter, **self._processor_options('logs'), meter_provider=self._meter()))
                provider.add_log_record_processor(processor)
            self.use_logger_provider(provider)
            return True
        except Exception as error:
            if isinstance(error, ImportError):
                logging.getLogger(__name__).warning(
                    'OTel log export unavailable; install opentelemetry-hooks[logs] (%s)', type(error).__name__)
            else:
                logging.getLogger(__name__).warning('OTel log export unavailable (%s)', type(error).__name__)
            self.logger_provider = self.log_handler = None
            self.failures.add('logs')
            self.record_health('logs', False, error)
            with contextlib.suppress(Exception):
                if provider is not None:
                    provider.shutdown()
                elif exporter is not None:
                    exporter.shutdown()
            return False

    @contextlib.contextmanager
    def acquire_lock(self, path):
        if self.lock_provider is not None:
            with self.lock_provider(path):
                yield
            return
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        timeout = self._number('IDE_OTEL_STATE_LOCK_TIMEOUT_SECONDS', 2.0)
        started, descriptor = self.clock.time(), None
        while descriptor is None:
            try:
                descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
            except FileExistsError:
                try:
                    if self.clock.time() - os.path.getmtime(path) > max(5.0, timeout * 5):
                        os.remove(path)
                except OSError:
                    pass
                if self.clock.time() - started > timeout:
                    raise TimeoutError('timed out acquiring state lock')
                self.clock.sleep(0.01)
        try:
            yield
        finally:
            os.close(descriptor)
            with contextlib.suppress(OSError):
                os.remove(path)

    def enable_file(self, path, expected_session_key=None, *, standalone_only=False):
        if path in self.file_exporter_paths:
            return
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        if self.tracer_provider is not None:
            exporter = _FileSpanExporter(self, path, expected_session_key, standalone_only=standalone_only)
            self.tracer_provider.add_span_processor(SimpleSpanProcessor(exporter, meter_provider=self._meter()))
            self.file_exporter_paths.add(path)

    def enable_console(self):
        if self.console_exporter_registered or self.tracer_provider is None:
            return
        from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor
        self.tracer_provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter(), meter_provider=self._meter()))
        self.console_exporter_registered = True

    def enable_console_logs(self):
        if self.logger_provider is None:
            return
        from opentelemetry.sdk._logs.export import SimpleLogRecordProcessor
        try:
            from opentelemetry.sdk._logs.export import ConsoleLogRecordExporter as Exporter
        except ImportError:
            from opentelemetry.sdk._logs.export import ConsoleLogExporter as Exporter
        self.logger_provider.add_log_record_processor(SimpleLogRecordProcessor(Exporter(), meter_provider=self._meter()))

    def _flush_signal(self, provider, signal, timeout_millis, budget):
        if provider is None:
            return signal != 'traces'
        result = [False]
        def flush():
            try:
                result[0] = not hasattr(provider, 'force_flush') or provider.force_flush(timeout_millis=timeout_millis) is not False
            except Exception as error:
                self.failures.add(signal)
                self.record_health(signal, False, error)
        deadline = getattr(budget, 'deadline', None)
        if deadline is None:
            flush()
        else:
            remaining = min(timeout_millis / 1000, deadline - self.clock.monotonic())
            if remaining <= 0:
                return False
            worker = threading.Thread(target=flush, daemon=True)
            worker.start()
            worker.join(remaining)
            if worker.is_alive():
                return False
        return result[0] and signal not in self.failures

    def flush(self, timeout_millis=500, *, authoritative_signal=None, budget=None):
        budget = budget or self.budget
        traces = self._flush_signal(self.tracer_provider, 'traces', timeout_millis, budget)
        logs = self._flush_signal(self.logger_provider, 'logs', timeout_millis, budget)
        return traces if authoritative_signal == 'traces' else logs if authoritative_signal == 'logs' else traces and logs

    def emit_log(self, event_name, data, span=None, *, error=None):
        if self.log_handler is None or data.get('_hook_log_body') is None:
            return
        attrs = {'o11y.client.hook.event': event_name, 'o11y.client.telemetry_source': 'hook',
                 'o11y.client.hook_schema_version': '3', 'o11y.capture.mode': self.policy.mode,
                 'o11y.capture.policy_id': self.policy.fingerprint}
        for source, target in (('_hook_event_id', 'hook.event_id'), ('session_id', 'session_id'),
                               ('conversation_id', 'conversation_id'), ('turn_id', 'turn_id'), ('generation_id', 'generation_id'),
                               ('tool_use_id', 'tool_use_id'), ('tool_call_id', 'tool_call_id'), ('agent_id', 'agent_id')):
            if data.get(source) is not None:
                attrs['o11y.client.' + target] = data[source]
        if data.get('_hook_provider_adapter'):
            attrs['o11y.client.hook.provider_adapter'] = data['_hook_provider_adapter']
        invocation = data.get('tool_use_id') or data.get('tool_call_id') or data.get('call_id')
        if invocation is not None:
            attrs['gen_ai.tool.call.id'] = invocation
        for source, target in (('_hook_event_time_ns', 'o11y.time.event_ns'), ('_hook_observed_time_ns', 'o11y.time.observed_ns')):
            if type(data.get(source)) is int:
                attrs[target] = data[source]
        attrs.update(data.get('_emission_log_attributes') or {})
        current = span or self.trace.get_current_span()
        context = current.get_span_context() if current is not None else None
        if context is not None and context.is_valid:
            attrs['trace_id'], attrs['span_id'] = f'{context.trace_id:032x}', f'{context.span_id:016x}'
        if error is None:
            status = data.get('status') or data.get('mcp_status')
            status = status.lower() if isinstance(status, str) else None
            error = not data.get('is_interrupt') and bool(
                data.get('_hook_failure_observed') or event_name in {'ErrorOccurred', 'PostToolUseFailure', 'StopFailure'}
                or data.get('error') is not None
                or type(data.get('error_length')) in (int, float) and data['error_length'] > 0
                or status in {'error', 'failed', 'failure'}
                or type(data.get('exit_code')) is int and data['exit_code'] != 0)
        record = logging.LogRecord('otel_hook.hooks', logging.ERROR if error else logging.INFO, '', 0,
                                   data['_hook_log_body'], (), None)
        if type(attrs.get('o11y.time.event_ns')) is int:
            record.created = attrs['o11y.time.event_ns'] / 1e9
        record.__dict__.update(attrs)
        try:
            self.log_handler.handle(record)
        except Exception as error:
            self.failures.add('logs')
            self.record_health('logs', False, error)

    def _context(self, trace_id, span_id, flags=1, tracestate=None, *, is_remote=True):
        if not span_id:
            return self.sdk.Context()
        state = self.sdk.TraceState.from_header([tracestate]) if tracestate else self.sdk.TraceState()
        context = self.sdk.SpanContext(int(trace_id, 16), int(span_id, 16), is_remote,
                                       self.sdk.TraceFlags(flags), state)
        return self.sdk.trace.set_span_in_context(self.sdk.NonRecordingSpan(context))

    def emit(self, snapshot, budget=None):
        if budget is not None:
            self.budget = budget
        if self.sdk_disabled:
            ids = tuple(record.span_id for record in snapshot.records)
            return DeliveryReceipt(ids, True, True, suppressed_span_ids=ids)
        if not self.load() or not self.initialize(dict(snapshot.resource_attributes)):
            return DeliveryReceipt((), False, False, False)
        targets = self._adopt_provider(self.tracer_provider)
        with self._delivery_lock:
            self._exported_by_target.clear()
            self._file_writes.clear()
            self._sampling_drops.clear()
        self.failures.clear()
        wants_logs = self.policy.logs_enabled and any(record.log_body is not _MISSING for record in snapshot.records)
        logs_initialized = not wants_logs or self.initialize_logs(dict(snapshot.resource_attributes))
        version = self.distro_version if snapshot.scope_version is None else snapshot.scope_version
        tracer = self.trace.get_tracer(snapshot.scope_name, version)
        attempted, contexts, started, visiting = [], {}, {}, set()
        records = {(int(record.trace_id, 16), int(record.span_id, 16)): record for record in snapshot.records}

        def start(record):
            key = (int(record.trace_id, 16), int(record.span_id, 16))
            if key in started:
                return started[key]
            if key in visiting:
                raise ValueError('cyclic snapshot parentage')
            visiting.add(key)
            parent_key = (int(record.parent_trace_id or record.trace_id, 16), int(record.parent_span_id, 16)) if record.parent_span_id else None
            if parent_key in records:
                parent_span = start(records[parent_key])
                parent_facts = parent_span.get_span_context()
                remote = False if record.parent_is_remote is None else record.parent_is_remote
                parent = self.sdk.trace.set_span_in_context(self.sdk.NonRecordingSpan(self.sdk.SpanContext(
                    parent_facts.trace_id, parent_facts.span_id, remote,
                    parent_facts.trace_flags, parent_facts.trace_state)))
            else:
                parent = self._context(record.parent_trace_id or record.trace_id, record.parent_span_id,
                                       record.trace_flags, record.tracestate,
                                       is_remote=record.parent_is_remote is not False)
            links = [self.sdk.Link(self.sdk.SpanContext(int(link.trace_id, 16), int(link.span_id, 16), link.is_remote,
                            self.sdk.TraceFlags(link.trace_flags),
                            self.sdk.TraceState.from_header([link.tracestate]) if link.tracestate else self.sdk.TraceState()),
                                  dict(link.attributes)) for link in record.links]
            sampling_token = self._sampling_identity.set(key)
            try:
                with export_identity(record.trace_id, record.span_id):
                    span = tracer.start_span(record.name, context=parent, start_time=record.start_time_ns,
                                             attributes=dict(record.attributes), links=links)
            finally:
                self._sampling_identity.reset(sampling_token)
            # SamplingResult may intentionally omit returned attributes. These
            # are also applied after creation, as canonical enrichment requires.
            span.set_attributes(dict(record.attributes))
            started[key] = span
            context = span.get_span_context()
            contexts[record.span_id] = SpanContextFacts(f'{context.trace_id:032x}', f'{context.span_id:016x}',
                                                       int(context.trace_flags), context.trace_state.to_header() or None)
            visiting.remove(key)
            return span

        for record in snapshot.records:
            try:
                span = start(record)
                identity = ((record.standalone_file, int(record.trace_id, 16), int(record.span_id, 16))
                            if record.standalone_file is not None else None)
                token = self.standalone_identity.set(identity)
                try:
                    with self.sdk.use_span(span, end_on_exit=False):
                        if record.error:
                            if not record.attributes.get('error.type'):
                                span.set_attribute('error.type', '_OTHER')
                            span.set_status(self.sdk.Status(self.sdk.StatusCode.ERROR))
                        if record.log_body is not _MISSING and logs_initialized and self.policy.logs_enabled:
                            self.emit_log(record.event_name or record.name,
                                {'_hook_log_body': _thaw(record.log_body), '_emission_log_attributes': _thaw(record.log_attributes)},
                                span, error=record.error)
                    span.end(end_time=record.end_time_ns)
                    attempted.append(record.span_id)
                finally:
                    self.standalone_identity.reset(token)
            except Exception as error:
                self.failures.add('traces')
                self.record_health('traces', False, error)
                break
        drained = self._flush_signal(self.tracer_provider, 'traces', 500, budget or self.budget)
        with self._delivery_lock:
            dropped = set(self._sampling_drops)
            if targets:
                exported = set.intersection(*(self._exported_by_target.get(target, set()) for target in targets))
            else:
                exported = set(self._file_writes)
        expected = set(records)
        traces = expected <= dropped or drained and expected <= (exported | dropped)
        if not traces:
            self.failures.add('traces')
            self.record_health('traces', False)
        logs = logs_initialized and self._flush_signal(self.logger_provider, 'logs', 500, budget or self.budget)
        ordered_exported = tuple(record.span_id for record in snapshot.records if (int(record.trace_id, 16), int(record.span_id, 16)) in exported)
        ordered_dropped = tuple(record.span_id for record in snapshot.records if (int(record.trace_id, 16), int(record.span_id, 16)) in dropped)
        return DeliveryReceipt(tuple(attempted), traces, logs, exported_span_ids=ordered_exported,
                               sampled_out_span_ids=ordered_dropped, span_contexts=contexts)

    def shutdown(self):
        for provider in (self.tracer_provider, self.logger_provider):
            if provider is not None and hasattr(provider, 'shutdown'):
                provider.shutdown()
        self.tracer_provider = self.logger_provider = self.log_handler = None


SpanEmitter = TelemetryRuntime
