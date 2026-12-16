"""The ClickHouse exporters store a string UTF-8 cannot encode with `?` in its place, and
each export is written."""

from __future__ import annotations

import logging

import pytest
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import (
    InMemoryLogRecordExporter,
    LogRecordExportResult,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, MetricExportResult
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Status, StatusCode

from server.observability import otel_exporters
from tests.unit.insert_encoding import OtelEncodingClient

TEXT = "x-\ud800"


def _client(monkeypatch: pytest.MonkeyPatch) -> OtelEncodingClient:
    client = OtelEncodingClient()
    monkeypatch.setattr(otel_exporters, "_make_ch_client_for_otel", lambda: client)
    return client


class _Text:
    def __str__(self) -> str:
        return TEXT


def test_an_attribute_value_of_any_kind_is_stored_as_valid_unicode() -> None:
    attributes = {"a": TEXT, "b": [TEXT, "v"], "c": _Text(), "d": True, "e": 3}

    assert otel_exporters._attrs_to_map(attributes) == {
        "a": "x-?",
        "b": "x-?,v",
        "c": "x-?",
        "d": "true",
        "e": "3",
    }


def test_a_span_batch_is_written_when_a_span_holds_a_string_utf8_cannot_encode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    tracer = provider.get_tracer("loom")
    with tracer.start_as_current_span("op") as span:
        span.set_attribute("loom.agent", "planner")
    with tracer.start_as_current_span("op") as span:
        span.set_attribute("loom.agent", TEXT)
        span.set_attribute("langfuse.trace.tags", ["org:o", f"namespace:{TEXT}"])
        span.add_event("note", {"detail": TEXT})
        span.set_status(Status(StatusCode.ERROR, TEXT))

    result = otel_exporters._make_clickhouse_span_exporter("loom").export(
        memory.get_finished_spans()
    )

    assert result is SpanExportResult.SUCCESS
    assert [(table, len(rows)) for table, rows in client.inserts] == [("otel_traces", 2)]
    ordinary, row = client.inserts[0][1]
    assert ordinary["SpanAttributes"]["loom.agent"] == "planner"
    assert row["SpanAttributes"]["loom.agent"] == "x-?"
    assert row["SpanAttributes"]["langfuse.trace.tags"] == "org:o,namespace:x-?"
    assert row["StatusMessage"] == "x-?"
    assert row["Events.Attributes"] == [{"detail": "x-?"}]


def test_a_log_batch_is_written_when_a_line_holds_a_string_utf8_cannot_encode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    memory = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(memory))
    logger = logging.getLogger("tests.otel_exporter_rows_encode")
    level, propagate = logger.level, logger.propagate
    handler = LoggingHandler(logger_provider=provider)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        logger.info("read ns=%s", "team")
        logger.info("read ns=%s", TEXT, extra={"loom.namespace": TEXT})
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
        logger.propagate = propagate

    result = otel_exporters._make_clickhouse_log_exporter("loom").export(memory.get_finished_logs())

    assert result is LogRecordExportResult.SUCCESS
    assert [(table, len(rows)) for table, rows in client.inserts] == [("otel_logs", 2)]
    row = client.inserts[0][1][1]
    assert row["Body"] == "read ns=x-?"
    assert row["LogAttributes"]["loom.namespace"] == "x-?"


def test_every_metric_export_is_written_when_a_series_holds_a_string_utf8_cannot_encode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("loom")
    counter = meter.create_counter("loom.requests")
    duration = meter.create_histogram("loom.request.duration")
    exporter = otel_exporters._make_clickhouse_metric_exporter("loom")
    counter.add(1, {"loom.namespace": "team"})
    counter.add(1, {"loom.namespace": TEXT})
    duration.record(3.0, {"loom.namespace": TEXT})

    first = exporter.export(reader.get_metrics_data())
    counter.add(1, {"loom.namespace": "team"})
    second = exporter.export(reader.get_metrics_data())

    assert first is MetricExportResult.SUCCESS
    assert second is MetricExportResult.SUCCESS
    assert [(table, len(rows)) for table, rows in client.inserts] == [
        ("otel_metrics_sum", 2),
        ("otel_metrics_histogram", 1),
        ("otel_metrics_sum", 2),
        ("otel_metrics_histogram", 1),
    ]
    for _, rows in (client.inserts[0], client.inserts[2]):
        assert "x-?" in [row["Attributes"]["loom.namespace"] for row in rows]
