"""
Ships application logs over OTLP/HTTP (Grafana Cloud's OTLP gateway, or any
OpenTelemetry collector), batched in a background thread.

Configured with the standard OpenTelemetry env vars, which the exporter reads
itself; settings.py only adds the handler when an endpoint is set:
    OTEL_EXPORTER_OTLP_ENDPOINT=https://otlp-gateway-<region>.grafana.net/otlp
    OTEL_EXPORTER_OTLP_HEADERS=Authorization=Basic%20<base64 of instanceId:token>
"""
import logging
import os

_logger_provider = None


def otlp_logs_configured():
    return bool(os.getenv('OTEL_EXPORTER_OTLP_LOGS_ENDPOINT') or os.getenv('OTEL_EXPORTER_OTLP_ENDPOINT'))


def build_otlp_handler(service_name, environment):
    """logging.config factory: one LoggerProvider per process, shared by every
    logger using the handler.

    Fail-safe by design: observability must never take the application down.
    This runs inside Django's logging ``dictConfig`` at process start, so any
    exception here (a missing/moved OpenTelemetry symbol, an exporter that
    won't initialise, etc.) would otherwise surface as
    ``ValueError: Unable to configure handler 'otlp'`` and crash every gunicorn
    worker on boot. Instead we catch everything, warn once to stderr, and return
    an inert handler so logging config still succeeds and the app boots; it
    simply runs without OTLP log shipping until the dependency is fixed.

    (OpenTelemetry SDK 1.46.0 removed ``LoggingHandler`` from
    ``opentelemetry.sdk._logs``; the import paths below are tried in order so we
    work across SDK versions, and requirements.txt pins the SDK to a range where
    the primary path exists.)
    """
    try:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.sdk.resources import Resource

        try:
            # OTel SDK < 1.46 exposes the stdlib-logging bridge here.
            from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
        except ImportError:
            # Newer SDKs: LoggerProvider is in the stable module; LoggingHandler
            # may be in the stable module or its _internal package.
            from opentelemetry.sdk.logs import LoggerProvider  # type: ignore
            try:
                from opentelemetry.sdk.logs import LoggingHandler  # type: ignore
            except ImportError:
                from opentelemetry.sdk.logs._internal import LoggingHandler  # type: ignore

        try:
            from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
        except ImportError:
            from opentelemetry.sdk.logs.export import BatchLogRecordProcessor  # type: ignore

        global _logger_provider
        if _logger_provider is None:
            _logger_provider = LoggerProvider(resource=Resource.create({
                "service.name": service_name,
                "deployment.environment": environment,
            }))
            _logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
        return LoggingHandler(level=logging.NOTSET, logger_provider=_logger_provider)
    except Exception as exc:  # noqa: BLE001 — deliberately catch-all; see docstring
        import sys
        print(
            "WARNING: OTLP log handler could not be initialised "
            f"({type(exc).__name__}: {exc}); continuing without OTLP log shipping.",
            file=sys.stderr,
        )
        return logging.NullHandler()
