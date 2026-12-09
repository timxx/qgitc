import unittest
from types import SimpleNamespace

from qgitc.otelimpl import LogFilterProcessor


def _logData(attributes):
    # Duck-typed stand-in for the sdk log data object, so this test does not
    # depend on private OpenTelemetry modules that keep moving between releases.
    return SimpleNamespace(
        log_record=SimpleNamespace(attributes=attributes))


class TestLogFilterProcessor(unittest.TestCase):

    def testOnEmitRemovesFileDir(self):
        logData = _logData(
            {"code.file.path": "/path/to/sensitive/file.txt"})

        LogFilterProcessor().on_emit(logData)

        self.assertEqual(
            logData.log_record.attributes["code.file.path"], "file.txt")

    def testEmitRemovesFileDir(self):
        # OpenTelemetry < 1.41 calls `emit` instead of `on_emit`.
        logData = _logData(
            {"code.file.path": "/path/to/sensitive/file.txt"})

        LogFilterProcessor().emit(logData)

        self.assertEqual(
            logData.log_record.attributes["code.file.path"], "file.txt")

    def testMissingFilePathIsIgnored(self):
        logData = _logData({"other": "value"})

        LogFilterProcessor().on_emit(logData)

        self.assertEqual(logData.log_record.attributes, {"other": "value"})

    def testNoAttributesIsIgnored(self):
        LogFilterProcessor().on_emit(_logData(None))
