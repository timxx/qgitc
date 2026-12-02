# -*- coding: utf-8 -*-

import os
import sys
import tempfile
import time
import unittest

from qgitc.subprocessrunner import StreamingProcess

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def python(code):
    return [sys.executable, "-c", code]


class TestStreamingProcess(unittest.TestCase):

    def start(self, args, cwd=None, env=None):
        proc = StreamingProcess(args, cwd=cwd, env=env)
        proc.start()
        self.addCleanup(proc.close)
        return proc

    def testStreamsOutputBeforeExit(self):
        code = (
            "import sys, time\n"
            "sys.stdout.write('first\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(1.0)\n"
            "sys.stdout.write('second\\n')\n"
            "sys.stdout.flush()\n"
        )
        proc = self.start(python(code))

        started = time.monotonic()
        received = b""
        firstAt = None
        while not proc.finished:
            out, _err, _done = proc.pump(0.05)
            received += out
            if firstAt is None and b"first" in received:
                firstAt = time.monotonic() - started
            if time.monotonic() - started > 10:
                self.fail("child did not finish")

        self.assertIsNotNone(firstAt)
        self.assertLess(firstAt, 0.8, "first chunk arrived only after the exit")
        self.assertIn(b"second", received)

    def testReturnsExitCode(self):
        proc = self.start(python("import sys; sys.exit(3)"))
        self.assertEqual(proc.wait(10), 3)
        self.assertEqual(proc.returncode, 3)
        self.assertTrue(proc.finished)

    def testCapturesStderr(self):
        code = (
            "import sys\n"
            "sys.stdout.write('out\\n')\n"
            "sys.stderr.write('err\\n')\n"
            "sys.stdout.flush()\n"
            "sys.stderr.flush()\n"
        )
        proc = self.start(python(code))

        out = b""
        err = b""
        while True:
            chunkOut, chunkErr, done = proc.pump(0.05)
            out += chunkOut
            err += chunkErr
            if done:
                break

        self.assertIn(b"out", out)
        self.assertIn(b"err", err)
        self.assertEqual(proc.returncode, 0)

    def testReadsLargeOutput(self):
        size = 1024 * 1024
        code = (
            "import sys\n"
            f"data = b'x' * {size}\n"
            "sys.stdout.buffer.write(data)\n"
            "sys.stdout.buffer.flush()\n"
        )
        proc = self.start(python(code))

        out = b""
        while True:
            chunk, _err, done = proc.pump(0.05)
            out += chunk
            if done:
                break

        self.assertEqual(len(out), size)

    def testMissingProgramRaises(self):
        proc = StreamingProcess([os.path.join(
            tempfile.gettempdir(), "qgitc-no-such-program")])
        with self.assertRaises(OSError):
            proc.start()

    def testCloseStopsChild(self):
        proc = self.start(python("import time; time.sleep(30)"))
        self.assertTrue(proc.running)

        started = time.monotonic()
        proc.close()
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 5)
        self.assertFalse(proc.running)
        self.assertIsNotNone(proc.returncode)

    def testPumpDoesNotBlockLongerThanTimeout(self):
        proc = self.start(python("import time; time.sleep(1)"))

        started = time.monotonic()
        out, err, done = proc.pump(0.05)
        elapsed = time.monotonic() - started

        self.assertEqual(out, b"")
        self.assertEqual(err, b"")
        self.assertFalse(done)
        self.assertLess(elapsed, 0.5)

    def testWaitKeepsPipesDrained(self):
        size = 256 * 1024
        code = (
            "import sys, time\n"
            f"sys.stdout.buffer.write(b'y' * {size})\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(0.2)\n"
        )
        proc = self.start(python(code))

        self.assertEqual(proc.wait(10), 0)

        out = b""
        while True:
            chunk, _err, done = proc.pump(0.05)
            out += chunk
            if done:
                break
        self.assertEqual(len(out), size)

    def testHonoursCwdAndEnv(self):
        env = os.environ.copy()
        env["QGITC_TEST_VAR"] = "hello"
        with tempfile.TemporaryDirectory() as cwd:
            code = (
                "import os\n"
                "print(os.getcwd())\n"
                "print(os.environ.get('QGITC_TEST_VAR'))\n"
            )
            proc = self.start(python(code), cwd=cwd, env=env)

            out = b""
            while True:
                chunk, _err, done = proc.pump(0.05)
                out += chunk
                if done:
                    break

        lines = out.decode("utf-8").splitlines()
        self.assertEqual(os.path.realpath(lines[0]),
                         os.path.realpath(cwd))
        self.assertEqual(lines[1], "hello")

    def testCloseIsIdempotent(self):
        proc = self.start(python("import time; time.sleep(30)"))
        proc.close()
        proc.close()
        self.assertFalse(proc.running)

    def testDeliversStdinAndEof(self):
        code = (
            "import sys\n"
            "data = sys.stdin.buffer.read()\n"
            "sys.stdout.buffer.write(data.upper())\n"
            "sys.stdout.flush()\n"
        )
        proc = StreamingProcess(python(code), stdin=True)
        proc.start()
        self.addCleanup(proc.close)

        proc.write(b"hello\n")
        proc.closeStdin()

        out = b""
        while True:
            chunk, _err, done = proc.pump(0.05)
            out += chunk
            if done:
                break

        self.assertEqual(out, b"HELLO\n")
        self.assertEqual(proc.returncode, 0)

    def testWriteAfterStdinClosedIsIgnored(self):
        proc = StreamingProcess(
            python("import sys; sys.stdin.read()"), stdin=True)
        proc.start()
        self.addCleanup(proc.close)

        proc.closeStdin()
        proc.closeStdin()

        with self.assertRaises(RuntimeError):
            proc.write(b"ignored")

    def testWriteWithoutStdinIsRejected(self):
        proc = self.start(python("import time; time.sleep(30)"))
        with self.assertRaises(RuntimeError):
            proc.write(b"data")

    def testDoesNotImportQt(self):
        code = (
            "import sys\n"
            "import qgitc.subprocessrunner\n"
            "qt = [m for m in sys.modules "
            "if m.startswith(('PySide6', 'shiboken6'))]\n"
            "assert not qt, qt\n"
        )
        result = StreamingProcess(python(code), cwd=REPO_ROOT)
        result.start()

        out, err, _done = b"", b"", False
        while True:
            chunkOut, chunkErr, done = result.pump(0.05)
            out += chunkOut
            err += chunkErr
            if done:
                break
        result.close()

        self.assertEqual(out, b"")
        self.assertEqual(err, b"")
        self.assertEqual(result.returncode, 0)
