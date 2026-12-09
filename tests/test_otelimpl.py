# -*- coding: utf-8 -*-

import logging
import os
import unittest

from opentelemetry.sdk.resources import Resource

from qgitc.otelimpl import (
    LogFilterProcessor,
    LoggerProvider,
    LogRecordProcessor,
    OTelLoggingHandler,
)


class CapturingProcessor(LogRecordProcessor):
    """Keeps the log data that reached the end of the pipeline."""

    def __init__(self):
        self.logData = []

    # OpenTelemetry < 1.41 feeds processors through emit(), newer versions
    # feed them through on_emit().
    def emit(self, logData):
        self.logData.append(logData)

    def on_emit(self, logData):
        self.logData.append(logData)

    def shutdown(self, timeout_millis: float = 30000, **kwargs):
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


class TestOTelLoggingHandler(unittest.TestCase):

    def setUp(self):
        self.provider = LoggerProvider(
            resource=Resource.create({"service.name": "qgitc-test"}),
            shutdown_on_exit=False)
        self.provider.add_log_record_processor(LogFilterProcessor())
        self.processor = CapturingProcessor()
        self.provider.add_log_record_processor(self.processor)

        self.handler = OTelLoggingHandler(logging.INFO, self.provider)
        self.logger = logging.getLogger("qgitc.test.otel")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        self.logger.addHandler(self.handler)

    def tearDown(self):
        self.logger.removeHandler(self.handler)
        self.handler.close()
        self.provider.shutdown()

    def _logRecord(self):
        self.assertEqual(len(self.processor.logData), 1)
        return self.processor.logData[0].log_record

    def testEmitsStdlibRecord(self):
        self.logger.warning("hello %s", "world")

        record = self._logRecord()
        self.assertEqual(record.body, "hello world")
        self.assertEqual(record.severity_text, "WARN")
        self.assertEqual(record.severity_number.name, "WARN")
        self.assertEqual(
            record.attributes["code.function.name"], "testEmitsStdlibRecord")

    def testFilePathIsSanitized(self):
        self.logger.info("hello")

        record = self._logRecord()
        self.assertEqual(record.attributes["code.file.path"],
                         os.path.basename(__file__))

    def testExceptionIsRecorded(self):
        try:
            raise ValueError("boom")
        except ValueError:
            self.logger.exception("failed")

        attributes = self._logRecord().attributes
        self.assertEqual(attributes["exception.type"], "ValueError")
        self.assertEqual(attributes["exception.message"], "boom")
        self.assertIn("ValueError: boom", attributes["exception.stacktrace"])

    def testBelowLevelIsIgnored(self):
        self.logger.setLevel(logging.DEBUG)
        self.logger.debug("not exported")

        self.assertEqual(self.processor.logData, [])


if __name__ == "__main__":
    unittest.main()
