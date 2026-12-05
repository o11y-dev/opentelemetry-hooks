"""The emission boundary owns SDK providers and acknowledges signals separately."""
from dataclasses import dataclass
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from otel_hooks.capture import CapturePolicy
from otel_hooks.runtime.emission import ExportSnapshot, SpanLink, SpanRecord, TelemetryRuntime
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


@pytest.mark.parametrize('requested,expected', [(None, '0.16.0'), ('custom-version', 'custom-version')])
def test_snapshot_scope_uses_package_version_unless_explicit(tmp_path, requested, expected):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    service = runtime(tmp_path)
    service.load()
    service.distro_version = '0.16.0'
    exporter = InMemorySpanExporter()
    provider = TracerProvider(id_generator=PersistedIdGenerator())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    service.trace.set_tracer_provider(provider)
    record = SpanRecord('callback', '1' * 32, '2' * 16, 1, 2)
    snapshot = ExportSnapshot((record,)) if requested is None else ExportSnapshot((record,), scope_version=requested)
    assert service.emit(snapshot).traces_accepted
    span, = exporter.get_finished_spans()
    assert (span.instrumentation_scope.name, span.instrumentation_scope.version) == ('ide-hooks', expected)
    service.shutdown()


def test_snapshot_preserves_remote_parent_and_link_sampling_facts(tmp_path):
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.sampling import Decision, Sampler, SamplingResult
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    observed = {}
    class InspectSampler(Sampler):
        def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None, links=None, trace_state=None):
            parent = trace.get_current_span(parent_context).get_span_context()
            observed[name] = (parent.is_remote, tuple(link.context.is_remote for link in links or ()))
            return SamplingResult(Decision.RECORD_AND_SAMPLE)
        def get_description(self):
            return 'inspect-parent'

    service = runtime(tmp_path)
    service.load()
    exporter = InMemorySpanExporter()
    provider = TracerProvider(id_generator=PersistedIdGenerator(), sampler=InspectSampler())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    service.trace.set_tracer_provider(provider)
    parent = SpanRecord('parent', '1' * 32, '2' * 16, 1, 3, parent_span_id='3' * 16,
                        links=(SpanLink('4' * 32, '5' * 16, is_remote=True),))
    child = SpanRecord('child', '1' * 32, '6' * 16, 2, 3, parent_span_id='2' * 16)
    assert service.emit(ExportSnapshot((child, parent))).traces_accepted
    assert observed == {'parent': (True, (True,)), 'child': (False, ())}
    service.shutdown()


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
    assert not service.emit(ExportSnapshot(records)).traces_accepted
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
        monkeypatch.setenv('OTEL_SDK_DISABLED', 'true')
        service = runtime(tmp_path, logs=True, environment={
            'OTEL_EXPORTER_OTLP_PROTOCOL': 'http/protobuf',
            'OTEL_EXPORTER_OTLP_ENDPOINT': f'http://127.0.0.1:{server.server_port}/v1/traces',
            'OTEL_RESOURCE_ATTRIBUTES': 'service.name=resolved-service',
            'OTEL_SDK_DISABLED': 'false',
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
        assert all('authorization' not in {key.lower(): value for key, value in request[1].items()} for request in requests)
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


def test_batch_queue_eviction_is_not_a_delivery_acknowledgment(tmp_path, monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExportResult
    import threading

    release = threading.Event()
    exported = []
    class Exporter:
        def export(self, spans):
            release.wait(2)
            exported.extend(spans)
            return SpanExportResult.SUCCESS
        def shutdown(self):
            pass

    service = runtime(tmp_path)
    service.load()
    provider = TracerProvider(id_generator=PersistedIdGenerator())
    provider.add_span_processor(BatchSpanProcessor(Exporter(), max_queue_size=2,
        max_export_batch_size=2, schedule_delay_millis=60000))
    service.trace.set_tracer_provider(provider)
    health = []
    service.health_sink = lambda *args: health.append(args)
    flush = service._flush_signal
    def release_then_flush(*args, **kwargs):
        release.set()
        return flush(*args, **kwargs)
    monkeypatch.setattr(service, '_flush_signal', release_then_flush)
    service.enable_file(str(tmp_path / 'complete-local.jsonl'))
    records = tuple(SpanRecord('callback', '1' * 32, f'{index:016x}', index, index + 1) for index in range(1, 9))
    receipt = service.emit(ExportSnapshot(records))
    assert len(exported) < len(records)
    assert len((tmp_path / 'complete-local.jsonl').read_text().splitlines()) == len(records)
    assert not receipt.traces_accepted
    assert health[-1][:2] == ('traces', False)
    assert set(receipt.exported_span_ids) == {f'{span.context.span_id:016x}' for span in exported}
    provider.shutdown()
    recovered_provider = TracerProvider(id_generator=PersistedIdGenerator())
    recovered_provider.add_span_processor(SimpleSpanProcessor(Exporter()))
    service.trace.set_tracer_provider(recovered_provider)
    recovered = service.emit(ExportSnapshot(records))
    assert recovered.traces_accepted
    assert recovered.attempted_span_ids == receipt.attempted_span_ids
    service.shutdown()


def test_unprocessed_record_is_not_accepted_by_a_bare_file_only_provider(tmp_path):
    from opentelemetry.sdk.trace import TracerProvider
    service = runtime(tmp_path)
    service.load()
    service.trace.set_tracer_provider(TracerProvider(id_generator=PersistedIdGenerator()))
    record = SpanRecord('callback', '1' * 32, '2' * 16, 1, 2,
                        attributes={'o11y.client.session_id': 's'})
    assert not service.emit(ExportSnapshot((record,))).traces_accepted
    service.enable_file(str(tmp_path / 'spans.jsonl'), expected_session_key='s')
    accepted = service.emit(ExportSnapshot((record,)))
    assert accepted.traces_accepted and accepted.exported_span_ids == ('2' * 16,)
    service.shutdown()


def test_intentional_sampler_drop_is_distinct_from_missing_delivery(tmp_path):
    from opentelemetry.sdk.trace import TracerProvider, sampling
    service = runtime(tmp_path)
    service.load()
    service.trace.set_tracer_provider(TracerProvider(id_generator=PersistedIdGenerator(), sampler=sampling.ALWAYS_OFF))
    receipt = service.emit(ExportSnapshot((SpanRecord('callback', '1' * 32, '2' * 16, 1, 2),)))
    assert receipt.traces_accepted
    assert receipt.exported_span_ids == ()
    assert receipt.sampled_out_span_ids == ('2' * 16,)
    assert receipt.suppressed_span_ids == ()
    service.shutdown()


def test_disabled_policy_is_suppressed_and_enabled_policy_ignores_ambient_disable(tmp_path, monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    snapshot = ExportSnapshot((SpanRecord('callback', '1' * 32, '2' * 16, 1, 2),))
    monkeypatch.setenv('OTEL_SDK_DISABLED', 'true')
    enabled = runtime(tmp_path / 'enabled', environment={'OTEL_SDK_DISABLED': 'false'})
    enabled.load()
    exported = InMemorySpanExporter()
    provider = TracerProvider(id_generator=PersistedIdGenerator())
    provider.add_span_processor(SimpleSpanProcessor(exported))
    enabled.trace.set_tracer_provider(provider)
    receipt = enabled.emit(snapshot)
    assert receipt.traces_accepted and len(exported.get_finished_spans()) == 1
    assert receipt.span_contexts['2' * 16].trace_id == '1' * 32
    monkeypatch.setenv('OTEL_SDK_DISABLED', 'false')
    disabled = runtime(tmp_path / 'disabled', environment={'OTEL_SDK_DISABLED': 'true'})
    suppressed = disabled.emit(snapshot)
    assert suppressed.traces_accepted
    assert suppressed.suppressed_span_ids == ('2' * 16,)
    assert suppressed.exported_span_ids == ()
    assert disabled.initialize({'service.name': 'disabled'})
    assert not disabled.trace.get_tracer('disabled').start_span('never-export').is_recording()
    disabled.shutdown()
    enabled.shutdown()


def test_bridge_runtime_error_is_contained_and_partial_logger_is_released(tmp_path, monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from otel_hooks.runtime import emission

    class BrokenBridge:
        def __init__(self, **kwargs):
            raise RuntimeError('bridge initialization failed')
    monkeypatch.setattr(emission, 'get_logging_handler', lambda: BrokenBridge)
    service = runtime(tmp_path, logs=True)
    service.load()
    traces = InMemorySpanExporter()
    provider = TracerProvider(id_generator=PersistedIdGenerator())
    provider.add_span_processor(SimpleSpanProcessor(traces))
    service.trace.set_tracer_provider(provider)
    receipt = service.emit(ExportSnapshot((SpanRecord('callback', '1' * 32, '2' * 16, 1, 2,
        event_name='Stop', log_body={'result': 'done'}),)))
    assert receipt.traces_accepted and not receipt.logs_accepted
    assert service.logger_provider is None and service.log_handler is None
    assert len(traces.get_finished_spans()) == 1
    service.shutdown()


def test_resource_attribute_values_preserve_sdk_percent_decoding(tmp_path):
    service = runtime(tmp_path, environment={'OTEL_RESOURCE_ATTRIBUTES': 'service.name=resolved%20service,custom=a%2Cb%3Dc'})
    resource = service._resource({})
    assert resource.attributes['service.name'] == 'resolved service'
    assert resource.attributes['custom'] == 'a,b=c'


def test_interleaved_http_instances_isolate_signal_header_fallback_and_ambient_credentials(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import requests.sessions

    captured = []
    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            captured.append((self.path, {key.lower(): value for key, value in self.headers.items()}))
            self.send_response(200)
            self.end_headers()
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Receiver)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    services = []
    try:
        monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
        monkeypatch.setenv('OTEL_EXPORTER_OTLP_HEADERS', 'authorization=ambient')
        monkeypatch.setattr(requests.sessions, 'get_netrc_auth', lambda *args, **kwargs: ('ambient-user', 'ambient-password'))
        base = f'http://127.0.0.1:{server.server_port}'
        for label, headers in [('one', {'OTEL_EXPORTER_OTLP_HEADERS': '', 'OTEL_EXPORTER_OTLP_TRACES_HEADERS': 'authorization=instance-one'}),
                               ('two', {'OTEL_EXPORTER_OTLP_HEADERS': 'Authorization=instance-two'}),
                               ('empty', {})]:
            service = runtime(tmp_path / label, environment={'OTEL_EXPORTER_OTLP_PROTOCOL': 'http/protobuf',
                'OTEL_EXPORTER_OTLP_ENDPOINT': base + '/' + label, **headers})
            assert service.initialize({'service.name': label}, disable_batch=True)
            services.append(service)
        monkeypatch.setenv('OTEL_EXPORTER_OTLP_HEADERS', 'authorization=ambient-later')
        snapshot = ExportSnapshot((SpanRecord('callback', '1' * 32, '2' * 16, 1, 2),))
        for service in reversed(services):
            assert service.emit(snapshot).traces_accepted
        by_path = dict(captured)
        assert by_path['/one'].get('authorization') == 'instance-one'
        assert by_path['/two'].get('authorization') == 'instance-two'
        assert 'authorization' not in by_path['/empty']
    finally:
        for service in services:
            service.shutdown()
        server.shutdown()
        server.server_close()
        worker.join()


def test_child_first_snapshot_uses_actual_parent_sampling_context(tmp_path):
    from opentelemetry.sdk.trace import TracerProvider, sampling
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    service = runtime(tmp_path)
    service.load()
    exported = InMemorySpanExporter()
    provider = TracerProvider(id_generator=PersistedIdGenerator(), sampler=sampling.ParentBased(sampling.ALWAYS_OFF))
    provider.add_span_processor(SimpleSpanProcessor(exported))
    service.trace.set_tracer_provider(provider)
    records = (SpanRecord('child', '1' * 32, '2' * 16, 2, 3, parent_span_id='3' * 16),
               SpanRecord('parent', '1' * 32, '3' * 16, 1, 4))
    receipt = service.emit(ExportSnapshot(records))
    assert receipt.traces_accepted
    assert exported.get_finished_spans() == ()
    assert set(receipt.sampled_out_span_ids) == {'2' * 16, '3' * 16}
    assert receipt.span_contexts['2' * 16].trace_flags == 0
    assert receipt.span_contexts['3' * 16].trace_flags == 0
    service.shutdown()


def test_intentional_sampler_drop_can_retire_after_flush_budget_expires(tmp_path):
    from opentelemetry.sdk.trace import TracerProvider, sampling
    import time
    service = runtime(tmp_path)
    service.load()
    service.trace.set_tracer_provider(TracerProvider(id_generator=PersistedIdGenerator(), sampler=sampling.ALWAYS_OFF))
    receipt = service.emit(ExportSnapshot((SpanRecord('callback', '1' * 32, '2' * 16, 1, 2),)),
                           budget=SimpleNamespace(deadline=time.monotonic() - 1))
    assert receipt.traces_accepted and receipt.sampled_out_span_ids == ('2' * 16,)
    service.shutdown()


def test_sampler_without_returned_attributes_still_retains_final_canonical_attributes(tmp_path):
    from opentelemetry.sdk.trace import TracerProvider, sampling
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import TraceState

    seen = []
    class Sampling(sampling.Sampler):
        def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None, links=None, trace_state=None):
            seen.append(dict(attributes or {}))
            return sampling.SamplingResult(sampling.Decision.RECORD_AND_SAMPLE,
                trace_state=TraceState([('sampler', 'observed')]))
        def get_description(self):
            return 'without-returned-attributes'
    service = runtime(tmp_path)
    service.load()
    exported = InMemorySpanExporter()
    provider = TracerProvider(id_generator=PersistedIdGenerator(), sampler=Sampling())
    provider.add_span_processor(SimpleSpanProcessor(exported))
    service.trace.set_tracer_provider(provider)
    attributes = {'o11y.client.session_id': 'child-session', 'gen_ai.request.model': 'served-model'}
    receipt = service.emit(ExportSnapshot((SpanRecord('child', '1' * 32, '2' * 16, 1, 2, attributes=attributes),)))
    assert receipt.traces_accepted and seen == [attributes]
    span, = exported.get_finished_spans()
    assert dict(span.attributes) == attributes
    assert receipt.span_contexts['2' * 16].tracestate == 'sampler=observed'
    service.shutdown()


def test_http_requests_freeze_resolved_proxies_and_ca_bundle(tmp_path, monkeypatch):
    import requests
    captured = []
    def send(self, prepared, **kwargs):
        captured.append((prepared, kwargs))
        response = requests.Response()
        response.status_code, response._content = 200, b''
        return response
    monkeypatch.setattr(requests.Session, 'send', send)
    service = runtime(tmp_path, environment={'OTEL_EXPORTER_OTLP_PROTOCOL': 'http/protobuf',
        'OTEL_EXPORTER_OTLP_ENDPOINT': 'https://collector.example.test/v1/traces',
        'https_proxy': 'http://snapshot-proxy.example:3128', 'REQUESTS_CA_BUNDLE': '/snapshot/ca.pem'})
    assert service.initialize({'service.name': 'frozen'}, disable_batch=True)
    monkeypatch.setenv('HTTPS_PROXY', 'http://ambient-proxy.example:8888')
    monkeypatch.setenv('REQUESTS_CA_BUNDLE', '/ambient/ca.pem')
    monkeypatch.setenv('CURL_CA_BUNDLE', '/ambient/curl-ca.pem')
    assert service.emit(ExportSnapshot((SpanRecord('callback', '1' * 32, '2' * 16, 1, 2),))).traces_accepted
    _, settings = captured[0]
    assert settings['proxies'] == {'https': 'http://snapshot-proxy.example:3128'}
    assert settings['verify'] == '/snapshot/ca.pem'
    service.shutdown()


def test_http_signal_headers_merge_with_common_overriding_duplicates(tmp_path, monkeypatch):
    import requests
    captured = []
    def send(self, prepared, **kwargs):
        captured.append({key.lower(): value for key, value in prepared.headers.items()})
        response = requests.Response()
        response.status_code, response._content = 200, b''
        return response
    monkeypatch.setattr(requests.Session, 'send', send)
    service = runtime(tmp_path, environment={'OTEL_EXPORTER_OTLP_PROTOCOL': 'http/protobuf',
        'OTEL_EXPORTER_OTLP_ENDPOINT': 'https://collector.example.test/v1/traces',
        'OTEL_EXPORTER_OTLP_HEADERS': 'common=value,Authorization=common-auth',
        'OTEL_EXPORTER_OTLP_TRACES_HEADERS': 'signal=value,authorization=signal-auth'})
    assert service.initialize({'service.name': 'merged'}, disable_batch=True)
    assert service.emit(ExportSnapshot((SpanRecord('callback', '1' * 32, '2' * 16, 1, 2),))).traces_accepted
    assert captured[0]['common'] == 'value' and captured[0]['signal'] == 'value'
    assert captured[0]['authorization'] == 'common-auth'
    service.shutdown()


def test_sdk_components_never_resolve_an_ambient_meter_provider(tmp_path, monkeypatch):
    import importlib
    import opentelemetry.metrics as metrics
    # Load both signals and processor modules before replacing imported getter aliases.
    for name in ('opentelemetry.sdk.trace.export', 'opentelemetry.sdk._logs.export',
                 'opentelemetry.exporter.otlp.proto.http.trace_exporter',
                 'opentelemetry.exporter.otlp.proto.http._log_exporter'):
        importlib.import_module(name)
    def ambient_getter():
        raise AssertionError('ambient meter provider must not be resolved')
    for name, module in tuple(sys.modules.items()):
        if name.startswith('opentelemetry') and getattr(module, 'get_meter_provider', None) is not None:
            monkeypatch.setattr(module, 'get_meter_provider', ambient_getter)
    monkeypatch.setattr(metrics, 'get_meter_provider', ambient_getter)
    monkeypatch.setenv('OTEL_PYTHON_METER_PROVIDER', 'not-installed-must-not-load')
    service = runtime(tmp_path, logs=True, environment={'IDE_OTEL_LOCAL_SPANS': 'true'})
    assert service.initialize({'service.name': 'local'}, disable_batch=True)
    assert service.initialize_logs({'service.name': 'local'}, disable_batch=True)
    service.enable_file(str(tmp_path / 'local.jsonl'))
    service.enable_console()
    service.enable_console_logs()
    for signal in ('traces', 'logs'):
        for protocol in ('grpc', 'http/protobuf'):
            service._exporter(signal, protocol).shutdown()
    service.shutdown()


def test_http_snapshot_proxy_bypass_and_ca_precedence(tmp_path, monkeypatch):
    import requests
    captured = []
    def send(self, prepared, **kwargs):
        captured.append(kwargs)
        response = requests.Response()
        response.status_code, response._content = 200, b''
        return response
    monkeypatch.setattr(requests.Session, 'send', send)
    monkeypatch.setenv('HTTPS_PROXY', 'http://ambient-proxy:8888')
    monkeypatch.setenv('REQUESTS_CA_BUNDLE', '/ambient/ca.pem')
    monkeypatch.setenv('CURL_CA_BUNDLE', '/ambient/curl.pem')
    vectors = [
        ('https://collector.example.test/v1/traces',
         {'HTTPS_PROXY': 'http://upper:3128', 'https_proxy': 'http://lower:3128',
          'REQUESTS_CA_BUNDLE': '/snapshot/requests.pem', 'CURL_CA_BUNDLE': '/snapshot/curl.pem'},
         {'https': 'http://lower:3128'}, '/snapshot/requests.pem'),
        ('https://collector.example.test/v1/traces',
         {'HTTPS_PROXY': 'http://upper:3128', 'https_proxy': '', 'CURL_CA_BUNDLE': '/snapshot/curl.pem'},
         {}, '/snapshot/curl.pem'),
        ('https://collector.example.test:443/v1/traces',
         {'HTTPS_PROXY': 'http://proxy:3128', 'NO_PROXY': 'collector.example.test:443'}, {}, True),
        ('https://10.1.2.3/v1/traces',
         {'ALL_PROXY': 'http://proxy:3128', 'NO_PROXY': '10.0.0.0/8'}, {}, True),
        ('https://collector.example.test/v1/traces',
         {'HTTPS_PROXY': 'http://proxy:3128', 'NO_PROXY': '.example.test'}, {}, True),
        ('https://collector.example.test/v1/traces',
         {'OTEL_EXPORTER_OTLP_TRACES_CERTIFICATE': '/snapshot/otel.pem',
          'REQUESTS_CA_BUNDLE': '/snapshot/requests.pem'}, {}, '/snapshot/otel.pem'),
        ('http://collector.example.test/v1/traces',
         {'REQUEST_METHOD': 'POST', 'HTTP_PROXY': 'http://untrusted:3128'}, {}, True),
    ]
    for index, (endpoint, environment, proxies, verify) in enumerate(vectors):
        service = runtime(tmp_path / str(index), environment={'OTEL_EXPORTER_OTLP_PROTOCOL': 'http/protobuf',
            'OTEL_EXPORTER_OTLP_ENDPOINT': endpoint, **environment})
        assert service.initialize({'service.name': 'precedence'}, disable_batch=True)
        assert service.emit(ExportSnapshot((SpanRecord('callback', '1' * 32, '2' * 16, 1, 2),))).traces_accepted
        assert captured[-1]['proxies'] == proxies
        assert captured[-1]['verify'] == verify
        service.shutdown()


def test_real_http_receiver_uses_snapshot_no_proxy_after_ambient_change(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    received = []
    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(self.rfile.read(int(self.headers['Content-Length'])))
            self.send_response(200)
            self.end_headers()
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Receiver)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    service = runtime(tmp_path, environment={'OTEL_EXPORTER_OTLP_PROTOCOL': 'http/protobuf',
        'OTEL_EXPORTER_OTLP_ENDPOINT': f'http://127.0.0.1:{server.server_port}/v1/traces',
        'HTTP_PROXY': 'http://127.0.0.1:1', 'NO_PROXY': '127.0.0.0/8',
        'OTEL_EXPORTER_OTLP_TIMEOUT': '0.2'})
    try:
        assert service.initialize({'service.name': 'bypass'}, disable_batch=True)
        monkeypatch.setenv('http_proxy', 'http://127.0.0.1:1')
        monkeypatch.setenv('HTTP_PROXY', 'http://127.0.0.1:1')
        monkeypatch.setenv('no_proxy', '')
        monkeypatch.setenv('NO_PROXY', '')
        assert service.emit(ExportSnapshot((SpanRecord('callback', '1' * 32, '2' * 16, 1, 2),))).traces_accepted
        assert len(received) == 1
    finally:
        service.shutdown()
        server.shutdown()
        server.server_close()
        worker.join()


def test_grpc_headers_preserve_common_or_signal_fallback_without_http_merging(tmp_path, monkeypatch):
    import opentelemetry.exporter.otlp.proto.grpc.trace_exporter as exporters
    captured = []
    class Exporter:
        def __init__(self, **kwargs):
            captured.append(dict(kwargs['headers']))
        def shutdown(self):
            pass
    monkeypatch.setattr(exporters, 'OTLPSpanExporter', Exporter)
    common = runtime(tmp_path / 'common', environment={
        'OTEL_EXPORTER_OTLP_HEADERS': 'common=value', 'OTEL_EXPORTER_OTLP_TRACES_HEADERS': 'signal=value'})
    common._exporter('traces', 'grpc').shutdown()
    signal = runtime(tmp_path / 'signal', environment={
        'OTEL_EXPORTER_OTLP_HEADERS': '', 'OTEL_EXPORTER_OTLP_TRACES_HEADERS': 'signal=value'})
    signal._exporter('traces', 'grpc').shutdown()
    assert captured == [{'common': 'value'}, {'signal': 'value'}]


def test_snapshot_no_proxy_respects_dns_label_boundaries_and_ports():
    from otel_hooks.runtime.emission import _proxy_settings
    proxy = {'https': 'http://snapshot-proxy:3128'}
    for no_proxy, bypassed, proxied in (
        ('example.com', ['example.com', 'child.example.com', 'example.com:443', 'child.example.com:443'],
         ['notexample.com', 'notexample.com:443', 'example.com.attacker.test']),
        ('example.com:443', ['example.com:443', 'child.example.com:443'],
         ['notexample.com:443', 'example.com:444', 'child.example.com:444']),
        ('.example.com', ['example.com', 'child.example.com'], ['notexample.com']),
    ):
        environment = {'HTTPS_PROXY': proxy['https'], 'NO_PROXY': no_proxy}
        for authority in bypassed:
            assert _proxy_settings(environment, 'https://' + authority + '/v1/traces') == {}, (no_proxy, authority)
        for authority in proxied:
            assert _proxy_settings(environment, 'https://' + authority + '/v1/traces') == proxy, (no_proxy, authority)
