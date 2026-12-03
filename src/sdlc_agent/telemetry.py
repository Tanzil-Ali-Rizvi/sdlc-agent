"""Traces, metrics and logs with OpenTelemetry.

Exports over OTLP/HTTP when OTEL_EXPORTER_OTLP_ENDPOINT is set (Grafana Cloud, or any collector); otherwise the API
is a no-op and nothing leaves the process. Spans follow the GenAI semantic conventions for model calls
(gen_ai.request.model, gen_ai.usage.input_tokens, ...). Prompt and completion text are never recorded: they may hold
code under change, and the issue text even after PHI redaction.

Logs are JSON lines on stdout carrying the trace id, so a log line can be followed to its trace.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import UTC, datetime
from typing import Any

from opentelemetry import metrics, trace

SERVICE = "sdlc-agent"
tracer = trace.get_tracer(SERVICE)
meter = metrics.get_meter(SERVICE)

runs_total = meter.create_counter("agent_runs_total", description="Runs finished, by outcome")
run_duration = meter.create_histogram("agent_run_duration_seconds", unit="s", description="Issue to outcome")
llm_tokens = meter.create_counter("agent_llm_tokens_total", description="Tokens by model and direction")
llm_calls = meter.create_counter("agent_llm_calls_total", description="Model calls by model and status")
llm_cost = meter.create_counter("agent_llm_cost_usd_total", unit="USD", description="List-price cost of model calls")
check_runs = meter.create_counter("agent_check_runs_total", description="Repository checks by name and result")
webhooks = meter.create_counter("agent_webhooks_total", description="Webhook deliveries by event and result")
policy_blocks = meter.create_counter("agent_policy_blocks_total", description="Runs stopped by a guardrail")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ctx = trace.get_current_span().get_span_context()
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if ctx.is_valid:
            out["trace_id"] = format(ctx.trace_id, "032x")
        for key, value in getattr(record, "fields", {}).items():
            out[key] = value
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


def log(logger: logging.Logger, msg: str, *, severity: int = logging.INFO, **fields: Any) -> None:
    logger.log(severity, msg, extra={"fields": fields})


def setup(environment: str = "dev", version: str = "dev") -> bool:
    """Configure logging, and exporters when an OTLP endpoint is configured. Returns True if exporting."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False

    from opentelemetry._logs import set_logger_provider
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({"service.name": SERVICE, "service.version": version,
                                "deployment.environment.name": environment})  # fmt: skip
    tp = TracerProvider(resource=resource)
    tp.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(tp)
    reader = PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=30000)
    metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))
    lp = LoggerProvider(resource=resource)
    lp.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    set_logger_provider(lp)
    root.addHandler(LoggingHandler(level=logging.INFO, logger_provider=lp))
    return True


def trace_id() -> str:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else ""


def shutdown() -> None:
    """Flush and stop exporters: a short-lived process (a CI runner, a serverless call) must not drop its data."""
    from opentelemetry._logs import get_logger_provider

    for provider in (trace.get_tracer_provider(), metrics.get_meter_provider(), get_logger_provider()):
        stop = getattr(provider, "shutdown", None)
        if stop:
            stop()
