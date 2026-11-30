"""§17.2092 — a burst of spans is buffered, not dropped, and the exporter's trouble is one line, not one per retry.

2026-11-30 11:01 UTC: Phoenix answered 503 ten times during the paper lab's daily ingest; the SDK-default
BatchSpanProcessor (2048 spans) logged "Queue full, dropping Span." and the exporter gave a batch up at its 10 s
deadline, after ~10 "Transient error … retrying" warnings. The processor is now sized from settings, and a
RepeatThrottle on the SDK's own loggers passes one line per kind per minute, with the count of the rest.
"""
from __future__ import annotations

import logging
import threading

import pytest

from app.config import Settings, settings
from app.observability import otel


def test_the_code_defaults_hold_a_collector_stall() -> None:
    fields = Settings.model_fields
    assert fields["otel_bsp_max_queue_size"].default == 16384
    assert fields["otel_bsp_max_export_batch_size"].default == 512
    assert fields["otel_bsp_schedule_delay_ms"].default == 5000
    assert fields["otel_export_timeout_s"].default == 30.0
    # the SDK's own defaults are what dropped spans: the queue is 8x, the per-batch deadline 3x
    assert fields["otel_bsp_max_queue_size"].default >= 8 * 2048
    assert fields["otel_export_timeout_s"].default > 10


def test_the_processor_is_built_from_settings(monkeypatch) -> None:
    monkeypatch.setattr(settings, "otel_bsp_max_queue_size", 4096)
    monkeypatch.setattr(settings, "otel_bsp_max_export_batch_size", 256)
    monkeypatch.setattr(settings, "otel_bsp_schedule_delay_ms", 2000)
    kwargs = otel.batch_processor_kwargs()
    assert kwargs == {"max_queue_size": 4096, "max_export_batch_size": 256, "schedule_delay_millis": 2000}

    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    processor = BatchSpanProcessor(InMemorySpanExporter(), **kwargs)  # the SDK accepts the pair
    try:
        assert processor._batch_processor._max_queue_size == 4096
        assert processor._batch_processor._max_export_batch_size == 256
    finally:
        processor.shutdown()


def test_a_batch_larger_than_the_queue_is_clamped_not_a_failed_init(monkeypatch) -> None:
    monkeypatch.setattr(settings, "otel_bsp_max_queue_size", 1024)
    monkeypatch.setattr(settings, "otel_bsp_max_export_batch_size", 4096)
    kwargs = otel.batch_processor_kwargs()
    assert kwargs["max_export_batch_size"] == 1024

    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    BatchSpanProcessor(InMemorySpanExporter(), **kwargs).shutdown()


def test_a_burst_of_spans_is_held_while_the_collector_refuses() -> None:
    """The live burst's shape, small: the exporter refuses (as Phoenix's 503s did) while spans arrive faster than
    one batch. The configured queue holds them all, and once the collector answers they all go out."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult

    gate = threading.Event()
    exported: list = []

    class StallingExporter(SpanExporter):
        def export(self, spans):
            gate.wait(10)  # the exporter sits in its retries
            exported.extend(spans)
            return SpanExportResult.SUCCESS

    processor = otel.counting_batch_processor(StallingExporter(), **otel.batch_processor_kwargs())  # init_tracing's
    assert isinstance(processor, BatchSpanProcessor)
    provider = TracerProvider()
    provider.add_span_processor(processor)
    tracer = provider.get_tracer("burst-2092")
    burst = 12_000  # more than five SDK-default queues; under the configured one
    for i in range(burst):
        with tracer.start_as_current_span(f"stmt-{i}"):
            pass
    gate.set()
    assert processor.force_flush(30_000)
    provider.shutdown()
    assert processor.dropped_total == 0
    assert len(exported) == burst


def _record(name: str, msg: str, *args) -> logging.LogRecord:
    return logging.LogRecord(name, logging.WARNING, __file__, 1, msg, args, None)


def test_a_repeated_exporter_warning_is_one_line_and_the_next_line_counts_the_rest() -> None:
    now = [1000.0]
    throttle = otel.RepeatThrottle(window_s=60, clock=lambda: now[0])
    name = "opentelemetry.exporter.otlp.proto.http.trace_exporter"
    template = "Transient error %s encountered while exporting %s batch, retrying in %.2fs."
    passed = []
    for delay in (0.99, 2.24, 0.80, 2.32, 3.33, 0.87, 2.39, 3.55, 0.93, 2.1):
        record = _record(name, template, "Service Unavailable", "span", delay)
        if throttle.filter(record):
            passed.append(record.getMessage())
        now[0] += 2
    assert passed == ["Transient error Service Unavailable encountered while exporting span batch, retrying in 0.99s."]

    # another kind passes on its own
    give_up = _record(name, "Failed to export %s batch due to timeout, max retries or shutdown.", "span")
    assert throttle.filter(give_up)

    now[0] += 60
    later = _record(name, template, "Service Unavailable", "span", 1.0)
    assert throttle.filter(later)
    assert later.getMessage() == ("Transient error Service Unavailable encountered while exporting span batch, "
                                  "retrying in 1.00s. (9 more like this in the last 60 s)")


def test_the_throttle_sits_on_the_loggers_the_installed_sdk_writes_to() -> None:
    from opentelemetry.exporter.otlp.proto.http import trace_exporter
    from opentelemetry.sdk import _shared_internal

    loggers = otel.throttle_exporter_logs()
    assert trace_exporter._logger in loggers  # "Transient error …", "Failed to export …"
    assert _shared_internal._logger in loggers  # "Queue full, dropping Span."
    for log in loggers:
        assert sum(isinstance(f, otel.RepeatThrottle) for f in log.filters) == 1
    otel.throttle_exporter_logs()  # idempotent
    for log in loggers:
        assert sum(isinstance(f, otel.RepeatThrottle) for f in log.filters) == 1


def test_spans_a_full_queue_drops_are_counted_in_one_line(caplog) -> None:
    """The SDK's own drop path, overflowing a tiny queue hundreds of times: the SDK says "Queue full" once whatever
    the number; the processor's one ``otel_spans_dropped`` line says how many — every span not exported."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

    gate = threading.Event()
    exported: list = []

    class Stalled(SpanExporter):
        def export(self, spans):
            gate.wait(10)
            exported.extend(spans)
            return SpanExportResult.SUCCESS

    caplog.set_level(logging.WARNING)
    processor = otel.counting_batch_processor(Stalled(), max_queue_size=16, max_export_batch_size=8,
                                              schedule_delay_millis=60_000)
    provider = TracerProvider()
    provider.add_span_processor(processor)
    tracer = provider.get_tracer("drop-2092")
    for i in range(500):
        with tracer.start_as_current_span(f"s{i}"):
            pass
    gate.set()
    provider.shutdown()

    assert processor.dropped_total > 400
    # every span is exported or counted; the count is read just before the SDK's emit, so a batch the worker pops in
    # between can make it one batch high at most
    assert 0 <= processor.dropped_total + len(exported) - 500 <= 8
    lines = [r.getMessage() for r in caplog.records if "otel_spans_dropped" in r.getMessage()]
    assert len(lines) == 1, lines
    assert f"dropped={processor.dropped_total} " in lines[0] and "max_queue_size=16 " in lines[0]


def test_a_drop_report_waits_for_its_window_then_reports_the_rest(caplog) -> None:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

    gate = threading.Event()

    class Stalled(SpanExporter):
        def export(self, spans):
            gate.wait(10)
            return SpanExportResult.SUCCESS

    caplog.set_level(logging.WARNING)
    processor = otel.counting_batch_processor(Stalled(), window_s=0.0, max_queue_size=16, max_export_batch_size=8,
                                              schedule_delay_millis=60_000)
    provider = TracerProvider()
    provider.add_span_processor(processor)
    tracer = provider.get_tracer("drop-window-2092")
    for i in range(40):
        with tracer.start_as_current_span(f"s{i}"):
            pass
    gate.set()
    provider.shutdown()
    lines = [r.getMessage() for r in caplog.records if "otel_spans_dropped" in r.getMessage()]
    # a zero window reports each drop as it happens; the counts add up to the total
    assert sum(int(m.split("dropped=")[1].split()[0]) for m in lines) == processor.dropped_total > 0


@pytest.mark.parametrize("name", ["OTEL_BSP_MAX_QUEUE_SIZE", "OTEL_BSP_MAX_EXPORT_BATCH_SIZE",
                                  "OTEL_BSP_SCHEDULE_DELAY_MS", "OTEL_EXPORT_TIMEOUT_S"])
def test_each_knob_is_wired_through_compose_and_documented(name: str) -> None:
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    assert f"{name}: \"${{{name}:-" in (root / "docker-compose.yml").read_text()
    assert f"# {name}=" in (root / ".env.example").read_text()


def test_init_tracing_wires_the_counting_processor_sized_from_settings(monkeypatch) -> None:
    """The production path: init_tracing builds the provider with this processor, these sizes and the exporter
    deadline. The global provider and the httpx/asyncpg instrumentation are stubbed — the test must not trace the
    rest of the suite."""
    from opentelemetry import trace
    from opentelemetry.instrumentation.asyncpg import AsyncPGInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    captured: list = []
    monkeypatch.setattr(trace, "set_tracer_provider", captured.append)
    monkeypatch.setattr(HTTPXClientInstrumentor, "instrument", lambda self, **kw: None)
    monkeypatch.setattr(AsyncPGInstrumentor, "instrument", lambda self, **kw: None)
    monkeypatch.setattr(otel, "_initialized", False)
    monkeypatch.setattr(settings, "otel_enabled", True)
    monkeypatch.setattr(settings, "otel_otlp_endpoint", "http://otel-plant.lan:4318/v1/traces")

    assert otel.init_tracing(None) is True
    (provider,) = captured
    try:
        (processor,) = provider._active_span_processor._span_processors
        assert type(processor).__name__ == "CountingBatchSpanProcessor"
        inner = processor._batch_processor
        assert inner._max_queue_size == settings.otel_bsp_max_queue_size == 16384
        assert inner._max_export_batch_size == 512
        assert inner._exporter._client._timeout == 30.0
    finally:
        provider.shutdown()
