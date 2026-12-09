# -*- coding: utf-8 -*-

import logging
import os
import platform
import sys
import threading
import time
import traceback
from typing import Dict

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from qgitc.common import logger
from qgitc.telemetry import TelemetryBase, TraceSpanBase

# OpenTelemetry 1.46 stabilized the logs API/SDK: the former private modules
# (`opentelemetry._logs`, `opentelemetry.sdk._logs`) became deprecated aliases,
# several constructors turned their arguments into keyword-only ones and the
# `LoggingHandler` helper was removed. Import from the new locations first and
# keep the old ones as a fallback, so both sides of that change keep working
# (e.g. Python 3.8 still resolves opentelemetry-sdk 1.33).
try:
    from opentelemetry.logs import LogRecord, SeverityNumber, set_logger_provider
except ImportError:  # OpenTelemetry < 1.46
    from opentelemetry._logs import LogRecord, SeverityNumber, set_logger_provider

try:
    from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
except ImportError:  # OpenTelemetry < 1.46
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter

try:
    from opentelemetry.sdk.logs import LoggerProvider, LogRecordProcessor
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
except ImportError:  # OpenTelemetry < 1.46
    from opentelemetry.sdk._logs import LoggerProvider, LogRecordProcessor
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor


# OTel severity names per standard logging level, including the intermediate
# "2"/"3"/"4" levels, see the log data model specification.
_SEVERITY_NAMES = {
    logging.DEBUG: ("DEBUG", "DEBUG2", "DEBUG3", "DEBUG4"),
    logging.INFO: ("INFO", "INFO2", "INFO3", "INFO4"),
    logging.WARNING: ("WARN", "WARN2", "WARN3", "WARN4"),
    logging.ERROR: ("ERROR", "ERROR2", "ERROR3", "ERROR4"),
    logging.CRITICAL: ("FATAL", "FATAL2", "FATAL3", "FATAL4"),
}

_VALID_BODY_TYPES = (bool, int, float, str, bytes)

_RESERVED_ATTRS = frozenset(vars(logging.LogRecord(
    "", 0, "", 0, "", (), None))) | frozenset(("message", "asctime"))


def _stdToOtelSeverity(levelNo: int) -> SeverityNumber:
    """Map a standard logging level to the matching OTel severity number."""

    if levelNo < logging.DEBUG:
        return SeverityNumber.UNSPECIFIED

    base = min(levelNo // 10 * 10, max(_SEVERITY_NAMES))
    names = _SEVERITY_NAMES[base]
    index = min(levelNo - base, len(names) - 1)
    return getattr(SeverityNumber, names[index], SeverityNumber.UNSPECIFIED)


class LogFilterProcessor(LogRecordProcessor):
    """Processor that removes sensitive information from log records."""

    def _sanitize(self, logData):
        attributes = getattr(getattr(logData, "log_record", None),
                             "attributes", None)
        if not attributes:
            return

        try:
            attributes["code.file.path"] = os.path.basename(
                attributes["code.file.path"])
        except (KeyError, TypeError):
            pass

    def emit(self, logData):
        # OpenTelemetry < 1.41 calls `emit` on the processors.
        self._sanitize(logData)

    def on_emit(self, logData):
        # OpenTelemetry >= 1.41 calls `on_emit` on the processors.
        self._sanitize(logData)

    def shutdown(self, timeout_millis: float = 30000, **kwargs):
        """No-op shutdown, accepting the timeout added in OpenTelemetry 1.46."""
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


class OTelLoggingHandler(logging.Handler):
    """Forward standard library log records into the OpenTelemetry pipeline.

    `opentelemetry.sdk._logs.LoggingHandler` was removed in OpenTelemetry 1.46,
    so QGitc ships its own equivalent that works with both the old and the new
    log SDK.
    """

    def __init__(self, level: int = logging.NOTSET, loggerProvider=None):
        super().__init__(level)
        self._loggerProvider = loggerProvider

    def _translate(self, record: logging.LogRecord) -> LogRecord:
        attributes = {key: value for key, value in vars(record).items()
                      if key not in _RESERVED_ATTRS}
        attributes["code.file.path"] = record.pathname
        attributes["code.function.name"] = record.funcName
        attributes["code.line.number"] = record.lineno

        if record.exc_info:
            excType, value, tb = record.exc_info
            if excType is not None:
                attributes["exception.type"] = excType.__name__
            if value is not None and value.args:
                attributes["exception.message"] = str(value.args[0])
            if tb is not None:
                attributes["exception.stacktrace"] = "".join(
                    traceback.format_exception(*record.exc_info))

        if self.formatter:
            body = self.format(record)
        elif not record.args and not isinstance(record.msg, str):
            # Keep the logged object when it can be sent as is, otherwise fall
            # back to a string so a broken payload can't drop the whole batch.
            if isinstance(record.msg, _VALID_BODY_TYPES):
                body = record.msg
            else:
                body = str(record.msg)
        else:
            body = record.getMessage()

        levelName = "WARN" if record.levelname == "WARNING" else record.levelname
        return LogRecord(
            timestamp=int(record.created * 1e9),
            observed_timestamp=time.time_ns(),
            severity_text=levelName,
            severity_number=_stdToOtelSeverity(record.levelno),
            body=body,
            attributes=attributes)

    def emit(self, record: logging.LogRecord) -> None:
        if self._loggerProvider is None:
            return

        try:
            otelLogger = self._loggerProvider.get_logger(record.name)
            otelLogger.emit(self._translate(record))
        except Exception:
            self.handleError(record)

    def flush(self) -> None:
        # The provider may emit logs itself while flushing, so run it in its
        # own thread to avoid deadlocking on the logging handler lock.
        provider = self._loggerProvider
        if provider is None or not hasattr(provider, "force_flush"):
            return

        def _flush():
            try:
                provider.force_flush()
            except Exception:
                pass

        try:
            threading.Thread(target=_flush, daemon=True).start()
        except Exception:
            pass


class OTelTraceSpan(TraceSpanBase):

    def __init__(self, span: trace.Span):
        self._impl = span

    def addTag(self, key: str, value: object):
        if self._impl is None:
            return
        self._impl.set_attribute(key, value)

    def addEvent(self, name: str, attributes: Dict[str, object] = None):
        if self._impl is None:
            return
        self._impl.add_event(name, attributes)

    def end(self) -> None:
        if self._impl is None:
            return
        self._impl.end()

    def setStatus(self, ok: bool, desc: str = None) -> None:
        if self._impl is None:
            return

        if ok:
            self._impl.set_status(trace.StatusCode.OK)
        else:
            self._impl.set_status(trace.StatusCode.ERROR, desc)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.end()


class OTelService(TelemetryBase):

    def __init__(self):
        self._isEnabled = False
        self.inited = False
        self._traceProvider = None
        self._loggerProvider = None

    def setupService(self, serviceName: str, serviceVersion: str, qtVersion: str, endPoint: str, auth: str = None):
        self._isEnabled = True
        self.inited = True

        arch = platform.machine().lower()
        if arch in ("amd64", "x86_64"):
            arch = "x86_64"
        elif arch in ("arm64", "aarch64"):
            arch = "arm64"
        resource = Resource.create(attributes={
            "service.name": serviceName,
            "service.version": serviceVersion,
            "py.version": sys.version.split()[0],
            "os.platform": sys.platform,
            "os.arch": arch,
            "qt.version": qtVersion
        })

        headers = None
        if auth:
            headers = {"Authorization": auth}

        self._setupTracer(resource, serviceName,
                          f"{endPoint}/v1/traces", headers)
        self._setupLogger(resource, serviceName,
                          f"{endPoint}/v1/logs", headers)

    def _setupTracer(self, resource: Resource, serviceName: str, otelEndpoint: str, headers: Dict[str, str]):
        traceProvder = TracerProvider(resource=resource)
        trace.set_tracer_provider(traceProvder)
        self._traceProvider = traceProvder

        exporter = OTLPSpanExporter(
            endpoint=otelEndpoint,
            timeout=1,
            headers=headers)

        processor = BatchSpanProcessor(
            exporter,
            export_timeout_millis=500)
        traceProvder.add_span_processor(processor)

        self._tracker = traceProvder.get_tracer(serviceName)

    def _setupLogger(self, resource: Resource, serviceName: str, otelEndpoint: str, headers: Dict[str, str]):
        provider = LoggerProvider(resource=resource)
        set_logger_provider(provider)
        self._loggerProvider = provider

        exporter = OTLPLogExporter(
            endpoint=otelEndpoint,
            timeout=1,
            headers=headers)

        provider.add_log_record_processor(LogFilterProcessor())

        # OpenTelemetry 1.46 made the arguments after `exporter` keyword-only.
        processor = BatchLogRecordProcessor(
            exporter,
            schedule_delay_millis=3000,
            export_timeout_millis=500)
        provider.add_log_record_processor(processor)

        logger = logging.getLogger()
        logger.addHandler(OTelLoggingHandler(logging.WARNING, provider))

        self._logger = logging.getLogger("_otel_")
        self._logger.propagate = False
        self._logger.addHandler(OTelLoggingHandler(logging.INFO, provider))
        self._logger.setLevel(logging.INFO)

    def startTrace(self, name: str):
        if not self._isEnabled:
            return OTelTraceSpan(None)

        span = self._tracker.start_span(name)
        return OTelTraceSpan(span)

    def logger(self):
        if not self._isEnabled:
            return logger
        return self._logger

    def shutdown(self):
        if not self._isEnabled:
            return

        if self._traceProvider is not None:
            self._traceProvider.shutdown()
        if self._loggerProvider is not None:
            self._loggerProvider.shutdown()
