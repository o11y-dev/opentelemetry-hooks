"""Injected application used by runtime unit tests instead of facade globals."""
from pathlib import Path
from contextlib import contextmanager
from dataclasses import replace

import otel_hook as entrypoint
from otel_hooks.runtime.application import RuntimeApplication
from otel_hooks.runtime.emission import TelemetryRuntime


SOURCE_FILE = str(Path(entrypoint.__file__).resolve())
# Collection-time placeholder; the fixture supplies an owned instance per test.
app = RuntimeApplication(source_file=SOURCE_FILE, environment={})


def set_paths(monkeypatch, application, **paths):
    """Arrange immutable path values on the test application's typed context."""
    monkeypatch.setattr(application, 'context', replace(application.context,
        paths=replace(application.context.paths, **paths)))


def set_invocation(monkeypatch, application, **invocation):
    """Arrange explicit hook invocation values for one test application."""
    monkeypatch.setattr(application, 'context', replace(application.context,
        invocation=replace(application.context.invocation, **invocation)))


@contextmanager
def override_paths(application, **paths):
    """Temporarily replace selected typed path fields, preserving other context changes."""
    original = {name: getattr(application.context.paths, name) for name in paths}
    application.context = replace(application.context, paths=replace(application.context.paths, **paths))
    try:
        yield
    finally:
        application.context = replace(application.context, paths=replace(application.context.paths, **original))


class _TestTransport:
    """Own injected SDK collectors independently of an application's settings."""

    def __init__(self, application):
        self.application = application
        self.traces = None
        self.tracer = None
        self.logs = None
        self.handler = None
        self.service = None
        self.trace_delivery = None
        self.signal_results = {}
        self.emitter = None

    def create(self, settings, paths, budget, health_sink=None, **kwargs):
        previous = self.service
        service = TelemetryRuntime(settings, paths, budget, health_sink, **kwargs)
        service.load()
        service.tracer_provider = self.traces
        if self.tracer is not None:
            service.trace.get_tracer = lambda *_args, **_kwargs: self.tracer
        service.logger_provider = self.logs
        service.log_handler = self.handler
        if previous is not None:
            service.file_exporter_paths = previous.file_exporter_paths
            service.standalone_identity = previous.standalone_identity
        # SDK collector lifetimes belong to the fixture, which closes them.
        service.shutdown = lambda: None
        emit = service.emit
        flush_signal = service._flush_signal

        def flush(provider, signal, timeout_millis, execution_budget=None):
            if signal in self.signal_results:
                return self.signal_results[signal]
            return flush_signal(provider, signal, timeout_millis, execution_budget)

        service._flush_signal = flush

        def deliver(snapshot, execution_budget=None):
            receipt = (self.emitter or emit)(snapshot, execution_budget)
            if receipt.initialized and self.trace_delivery is not None:
                accepted = self.trace_delivery(authoritative_signal='traces')
                receipt = replace(receipt, traces_accepted=receipt.traces_accepted and accepted,
                                  exported_span_ids=receipt.exported_span_ids if accepted else ())
            return receipt

        service.emit = deliver
        self.service = service
        return service


def _transport(application):
    current = getattr(application, '_test_transport', None)
    if current is None:
        current = _TestTransport(application)
        application._test_transport = current
        application.telemetry_factory = current.create
        application._telemetry = None
    return current


def use_trace_provider(application, provider):
    """Install an externally owned in-memory provider through the factory seam."""
    transport = _transport(application)
    transport.traces = provider
    if '_local_spans_enabled' not in vars(application):
        application._local_spans_enabled = lambda: False
    if transport.service is not None:
        transport.service.tracer_provider = provider


def use_tracer(application, tracer):
    """Supply the fixture's tracer to each newly configured transport instance."""
    transport = _transport(application)
    transport.tracer = tracer
    if transport.service is not None:
        transport.service.trace.get_tracer = lambda *_args, **_kwargs: tracer


def use_emitter(application, emitter):
    """Capture immutable snapshots with a fixture-owned delivery implementation."""
    _transport(application).emitter = emitter


def use_log_handler(application, handler, provider=None):
    """Keep a fixture-owned log collector available across settings changes."""
    transport = _transport(application)
    if handler is not None and provider is None:
        from types import SimpleNamespace
        provider = SimpleNamespace(force_flush=lambda **kwargs: True)
    transport.logs, transport.handler = provider, handler
    if transport.service is not None:
        transport.service.logger_provider = provider
        transport.service.log_handler = handler


def set_trace_delivery(application, callback):
    """Control acknowledgment of the immutable snapshot delivery receipt."""
    _transport(application).trace_delivery = callback


def set_signal_delivery(application, **results):
    """Specify independent SDK signal outcomes for acknowledgment contracts."""
    _transport(application).signal_results.update(results)


def emit_callback(application, event, data, provider, *, role='callback', session_ctx=None, batch_model=None):
    """Exercise active record preparation and real SDK emission with local collectors."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from otel_hooks.runtime.emission import ExportSnapshot
    from otel_hooks.timing import PersistedIdGenerator

    service = application.telemetry
    assert service.load()
    if service.tracer_provider is None:
        use_trace_provider(application, TracerProvider(id_generator=PersistedIdGenerator()))
        service = application.telemetry
    exporter = InMemorySpanExporter()
    service.tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    record, _ = application._prepare_span_record(
        name='callback', trace_id=application.new_uuid().hex, span_id=application.new_uuid().hex[:16],
        start_time_ns=1, end_time_ns=2, event_name=event, data=data, ide=provider,
        role=role, session_ctx=session_ctx, batch_model=batch_model,
    )
    receipt = service.emit(ExportSnapshot((record,)))
    assert receipt.traces_accepted
    span, = exporter.get_finished_spans()
    return span
