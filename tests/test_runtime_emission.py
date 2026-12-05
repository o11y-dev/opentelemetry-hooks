"""The emission boundary owns SDK providers and acknowledges signals separately."""
from dataclasses import dataclass
import json
import subprocess
import sys
from types import SimpleNamespace

from otel_hooks.capture import CapturePolicy
from otel_hooks.runtime.emission import ExportSnapshot, SpanRecord, TelemetryRuntime
from otel_hooks.timing import PersistedIdGenerator


@dataclass(frozen=True)
class Settings:
    environment: dict
    capture_policy: CapturePolicy = CapturePolicy()


def runtime(tmp_path, *, logs=False, environment=None):
    settings = Settings(environment or {}, CapturePolicy(logs_enabled=logs))
    paths = SimpleNamespace(lock_dir=str(tmp_path / 'locks'))
    return TelemetryRuntime(settings, paths, SimpleNamespace(deadline=None), lambda *args: None)


def test_import_does_not_load_sdk_or_create_state(tmp_path):
    script = """
import sys
from otel_hooks.runtime.emission import TelemetryRuntime, SpanRecord
assert not any(x.startswith('opentelemetry') for x in sys.modules)
"""
    result = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert not list(tmp_path.iterdir())


def test_runtime_provider_is_local_and_export_snapshot_is_owned(tmp_path):
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    global_provider = trace.get_tracer_provider()
    first, second = runtime(tmp_path / 'one'), runtime(tmp_path / 'two')
    assert first.load() and second.load()
    exporter = InMemorySpanExporter()
    provider = TracerProvider(id_generator=PersistedIdGenerator())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    first.trace.set_tracer_provider(provider)
    attrs = {'gen_ai.request.model': 'served-model', 'o11y.span.role': 'generation'}
    record = SpanRecord('generation', '1' * 32, '2' * 16, 123, 456,
                        parent_span_id='3' * 16, attributes=attrs)
    attrs['gen_ai.request.model'] = 'changed'
    receipt = first.emit(ExportSnapshot((record,)))
    assert receipt.traces_accepted and receipt.logs_accepted
    assert receipt.attempted_span_ids == ('2' * 16,)
    span, = exporter.get_finished_spans()
    assert span.context.trace_id == int('1' * 32, 16)
    assert span.context.span_id == int('2' * 16, 16)
    assert span.parent.span_id == int('3' * 16, 16)
    assert (span.start_time, span.end_time) == (123, 456)
    assert span.attributes['gen_ai.request.model'] == 'served-model'
    assert second.trace.get_tracer_provider() is None
    assert trace.get_tracer_provider() is global_provider
    first.shutdown()


def test_snapshot_logs_keep_json_types_and_nanoseconds(tmp_path):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import SimpleLogRecordProcessor, InMemoryLogRecordExporter

    service = runtime(tmp_path, logs=True)
    service.load()
    traces = InMemorySpanExporter()
    trace_provider = TracerProvider(id_generator=PersistedIdGenerator())
    trace_provider.add_span_processor(SimpleSpanProcessor(traces))
    service.trace.set_tracer_provider(trace_provider)
    logs = InMemoryLogRecordExporter()
    log_provider = LoggerProvider()
    log_provider.add_log_record_processor(SimpleLogRecordProcessor(logs))
    service.use_logger_provider(log_provider)
    body = {'nested': [1, False, {'response': 'Unicode é'}]}
    record = SpanRecord('callback', '1' * 32, '2' * 16, 111, 222,
                        event_name='AfterAgentResponse', log_body=body,
                        log_attributes={'o11y.time.event_ns': 1234567890123456789,
                                        'o11y.time.observed_ns': 1234567890123456799})
    body['nested'][2]['response'] = 'changed'
    receipt = service.emit(ExportSnapshot((record,)))
    assert receipt.traces_accepted and receipt.logs_accepted
    entry, = logs.get_finished_logs()
    log = entry.log_record
    assert log.body == {'nested': [1, False, {'response': 'Unicode é'}]}
    assert log.timestamp == 1234567890123456789
    assert log.observed_timestamp == 1234567890123456799
    assert log.trace_id == int('1' * 32, 16)
    assert log.span_id == int('2' * 16, 16)
    service.shutdown()


def test_log_failure_does_not_reject_accepted_traces(tmp_path):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import SimpleLogRecordProcessor
    try:
        from opentelemetry.sdk._logs.export import LogRecordExportResult as LogExportResult
    except ImportError:
        from opentelemetry.sdk._logs.export import LogExportResult

    class RejectLogs:
        def export(self, _):
            return LogExportResult.FAILURE
        def shutdown(self, **kwargs):
            pass

    service = runtime(tmp_path, logs=True)
    service.load()
    trace_provider = TracerProvider(id_generator=PersistedIdGenerator())
    trace_provider.add_span_processor(SimpleSpanProcessor(InMemorySpanExporter()))
    service.trace.set_tracer_provider(trace_provider)
    log_provider = LoggerProvider()
    log_provider.add_log_record_processor(SimpleLogRecordProcessor(service.decorate_exporter(RejectLogs(), 'logs')))
    service.use_logger_provider(log_provider)
    receipt = service.emit(ExportSnapshot((SpanRecord('callback', '1' * 32, '2' * 16, 1, 2,
                                                       event_name='Stop', log_body={'x': 1}),)))
    assert receipt.traces_accepted
    assert not receipt.logs_accepted
    assert service.flush(authoritative_signal='traces')
    service.shutdown()


def test_local_exporter_filters_session_and_standalone_ownership(tmp_path):
    from opentelemetry.sdk.trace import TracerProvider

    service = runtime(tmp_path)
    service.load()
    service.trace.set_tracer_provider(TracerProvider(id_generator=PersistedIdGenerator()))
    path = tmp_path / 'spans.jsonl'
    service.enable_file(str(path), expected_session_key='expected')
    records = tuple(SpanRecord('callback', '1' * 32, digit * 16, 1, 2,
                              attributes={'o11y.client.session_id': session})
                    for digit, session in [('2', 'expected'), ('3', 'other')])
    assert service.emit(ExportSnapshot(records)).traces_accepted
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(entries) == 1 and entries[0]['span_id'] == '2' * 16
    service.shutdown()


def test_missing_sdk_or_initialization_failure_never_accepts_records(tmp_path, monkeypatch):
    service = runtime(tmp_path)
    monkeypatch.setattr(service, 'load', lambda: False)
    receipt = service.emit(ExportSnapshot((SpanRecord('callback', '1' * 32, '2' * 16, 1, 2),)))
    assert not receipt.initialized and not receipt.traces_accepted
    assert receipt.attempted_span_ids == ()


def test_exporter_uses_resolved_settings_instead_of_later_process_environment(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    requests = []
    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append((self.path, dict(self.headers), self.rfile.read(int(self.headers['Content-Length']))))
            self.send_response(200)
            self.end_headers()
        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Receiver)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
        monkeypatch.setenv('OTEL_EXPORTER_OTLP_HEADERS', 'authorization=ambient-only')
        monkeypatch.setenv('OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT', '1')
        monkeypatch.setenv('OTEL_RESOURCE_ATTRIBUTES', 'service.name=ambient-service')
        service = runtime(tmp_path, logs=True, environment={
            'OTEL_EXPORTER_OTLP_PROTOCOL': 'http/protobuf',
            'OTEL_EXPORTER_OTLP_ENDPOINT': f'http://127.0.0.1:{server.server_port}/v1/traces',
            'OTEL_RESOURCE_ATTRIBUTES': 'service.name=resolved-service',
        })
        record = SpanRecord('callback', '1' * 32, '2' * 16, 1, 2,
                            attributes={'gen_ai.request.model': 'resolved-model'},
                            event_name='AfterAgentResponse', log_body={'answer': [1, False, 'é']},
                            log_attributes={'o11y.time.event_ns': 1234567890123456789,
                                            'o11y.time.observed_ns': 1234567890123456799})
        receipt = service.emit(ExportSnapshot((record,)))
        assert receipt.traces_accepted
        assert receipt.logs_accepted
        assert {request[0] for request in requests} == {'/v1/traces', '/v1/logs'}
        assert all('Authorization' not in request[1] for request in requests)
        requests_by_path = {request[0]: request for request in requests}
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
        exported = ExportTraceServiceRequest.FromString(requests_by_path['/v1/traces'][2])
        resource, = exported.resource_spans
        assert next(a.value.string_value for a in resource.resource.attributes if a.key == 'service.name') == 'resolved-service'
        span, = resource.scope_spans[0].spans
        assert next(a.value.string_value for a in span.attributes if a.key == 'gen_ai.request.model') == 'resolved-model'
        from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
        exported_logs = ExportLogsServiceRequest.FromString(requests_by_path['/v1/logs'][2])
        log, = exported_logs.resource_logs[0].scope_logs[0].log_records
        assert log.time_unix_nano == 1234567890123456789
        assert log.observed_time_unix_nano == 1234567890123456799
        assert log.trace_id == bytes.fromhex('1' * 32) and log.span_id == bytes.fromhex('2' * 16)
        assert next(a.value.string_value for a in log.attributes if a.key == 'o11y.client.hook.event') == 'AfterAgentResponse'
        service.shutdown()
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_root_snapshot_does_not_inherit_another_runtime_current_span(tmp_path):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    ambient = TracerProvider()
    exporter = InMemorySpanExporter()
    local = TracerProvider(id_generator=PersistedIdGenerator())
    local.add_span_processor(SimpleSpanProcessor(exporter))
    service = runtime(tmp_path)
    service.load()
    service.trace.set_tracer_provider(local)
    with ambient.get_tracer('ambient').start_as_current_span('unrelated'):
        assert service.emit(ExportSnapshot((SpanRecord('root', '1' * 32, '2' * 16, 1, 2),))).traces_accepted
    span, = exporter.get_finished_spans()
    assert span.parent is None
    assert span.context.trace_id == int('1' * 32, 16)
    service.shutdown()
    ambient.shutdown()


def test_deadline_bounds_a_provider_which_ignores_flush_timeout(tmp_path):
    import time
    class SlowProvider:
        def force_flush(self, **kwargs):
            time.sleep(0.2)
            return True

    service = runtime(tmp_path)
    service.tracer_provider = SlowProvider()
    started = time.monotonic()
    assert not service.flush(budget=SimpleNamespace(deadline=started + 0.02), authoritative_signal='traces')
    assert time.monotonic() - started < 0.15


def test_failed_trace_retry_reuses_snapshot_identity_and_sampling_attributes(tmp_path):
    from opentelemetry.sdk.trace import TracerProvider, sampling
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExportResult
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    samples = []
    class Sampling(sampling.Sampler):
        def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None, links=None, trace_state=None):
            samples.append(dict(attributes or {}))
            return sampling.SamplingResult(sampling.Decision.RECORD_AND_SAMPLE, attributes=attributes)
        def get_description(self):
            return 'capture-attributes'

    accepted = InMemorySpanExporter()
    class Flaky:
        failed = False
        def export(self, spans):
            if not self.failed:
                self.failed = True
                return SpanExportResult.FAILURE
            return accepted.export(spans)
        def shutdown(self, **kwargs):
            accepted.shutdown()

    service = runtime(tmp_path)
    service.load()
    provider = TracerProvider(id_generator=PersistedIdGenerator(), sampler=Sampling())
    provider.add_span_processor(SimpleSpanProcessor(service.decorate_exporter(Flaky(), 'traces')))
    service.trace.set_tracer_provider(provider)
    snapshot = ExportSnapshot((SpanRecord('generation', '1' * 32, '2' * 16, 123, 456,
        attributes={'gen_ai.request.model': 'served-model', 'gen_ai.provider.name': 'provider'}),))
    failed = service.emit(snapshot)
    assert not failed.traces_accepted and failed.attempted_span_ids == ('2' * 16,)
    recovered = service.emit(snapshot)
    assert recovered.traces_accepted and recovered.attempted_span_ids == failed.attempted_span_ids
    assert samples == [{'gen_ai.request.model': 'served-model', 'gen_ai.provider.name': 'provider'}] * 2
    span, = accepted.get_finished_spans()
    assert span.context.trace_id == int('1' * 32, 16)
    assert span.context.span_id == int('2' * 16, 16)
    assert (span.start_time, span.end_time) == (123, 456)
    service.shutdown()


def test_raising_log_bridge_cannot_abort_trace_emission(tmp_path):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    service = runtime(tmp_path, logs=True)
    service.load()
    traces = InMemorySpanExporter()
    provider = TracerProvider(id_generator=PersistedIdGenerator())
    provider.add_span_processor(SimpleSpanProcessor(traces))
    service.trace.set_tracer_provider(provider)
    service.logger_provider = SimpleNamespace(force_flush=lambda **kwargs: True)
    service.log_handler = SimpleNamespace(handle=lambda _: (_ for _ in ()).throw(ValueError('bridge failed')))
    receipt = service.emit(ExportSnapshot((SpanRecord('callback', '1' * 32, '2' * 16, 1, 2,
        event_name='Stop', log_body={'result': 'done'}),)))
    assert receipt.traces_accepted and not receipt.logs_accepted
    assert len(traces.get_finished_spans()) == 1
    service.shutdown()


def test_missing_optional_log_bridge_keeps_successful_traces(tmp_path, monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from otel_hooks.runtime import emission

    def unavailable():
        raise ImportError('optional bridge absent')
    monkeypatch.setattr(emission, 'get_logging_handler', unavailable)
    service = runtime(tmp_path, logs=True)
    service.load()
    traces = InMemorySpanExporter()
    provider = TracerProvider(id_generator=PersistedIdGenerator())
    provider.add_span_processor(SimpleSpanProcessor(traces))
    service.trace.set_tracer_provider(provider)
    receipt = service.emit(ExportSnapshot((SpanRecord('callback', '1' * 32, '2' * 16, 1, 2,
        event_name='Stop', log_body={'result': 'done'}),)))
    assert receipt.traces_accepted and not receipt.logs_accepted
    assert len(traces.get_finished_spans()) == 1
    assert service.logger_provider is None and service.log_handler is None
    service.shutdown()
