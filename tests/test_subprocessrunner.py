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

    def testReadsStdinFromAFile(self):
        code = (
            "import sys\n"
            "data = sys.stdin.buffer.read()\n"
            "sys.stdout.buffer.write(data.upper())\n"
        )
        with tempfile.NamedTemporaryFile("wb", suffix=".txt", delete=False) as f:
            f.write(b"from a file\n")
            path = f.name
        self.addCleanup(os.unlink, path)

        proc = StreamingProcess(python(code), stdin=path)
        proc.start()
        self.addCleanup(proc.close)

        out = b""
        while True:
            chunk, _err, done = proc.pump(0.05)
            out += chunk
            if done:
                break

        self.assertEqual(out, b"FROM A FILE\n")
        self.assertEqual(proc.returncode, 0)

    def testWriteDoesNotWaitForTheChild(self):
        """A child that reads lazily must not block the writer (git --stdin)."""
        code = (
            "import sys, time\n"
            "time.sleep(1.0)\n"
            "data = sys.stdin.buffer.read()\n"
            "sys.stdout.buffer.write(b'%d' % len(data))\n"
            "sys.stdout.flush()\n"
        )
        proc = StreamingProcess(python(code), stdin=True)
        proc.start()
        self.addCleanup(proc.close)

        payload = b"x" * (4 * 1024 * 1024)
        start = time.monotonic()
        proc.write(payload)
        proc.closeStdin()
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 0.5, "write() waited for the child")

        out = b""
        while True:
            chunk, _err, done = proc.pump(0.05)
            out += chunk
            if done:
                break

        self.assertEqual(out, str(len(payload)).encode())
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

    def testCloseStopsTheWholeProcessTree(self):
        # git.exe on Windows is a launcher for the real git.exe; killing only
        # the direct child leaves the grandchild holding the pipes, and closing
        # them then blocks the caller.  A synthetic grandchild reproduces that.
        proc = StreamingProcess(python(TREE_CODE))
        proc.start()
        grandchild = self._readPid(proc)

        started = time.monotonic()
        proc.close(terminateTimeout=0.2)
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 5.0,
                        "close() blocked while the grandchild held the pipes")
        self.assertTrue(self._waitGone(grandchild),
                        "the grandchild survived close()")

    def testKillStopsTheWholeProcessTree(self):
        proc = StreamingProcess(python(TREE_CODE))
        proc.start()
        grandchild = self._readPid(proc)

        proc.kill()

        self.assertTrue(self._waitGone(grandchild),
                        "the grandchild survived kill()")
        # The pipes are free now, so releasing them must not block.
        started = time.monotonic()
        proc.close()
        self.assertLess(time.monotonic() - started, 5.0)

    def testDetectsCrashedExitCodes(self):
        proc = StreamingProcess(["unused"])
        crashCode = 0xC0000005 if os.name == "nt" else -9
        normalCode = 3

        proc._proc = _FakeProc(crashCode)
        self.assertTrue(proc.crashed)

        proc._proc = _FakeProc(normalCode)
        self.assertFalse(proc.crashed)

        proc._killed = True
        proc._proc = _FakeProc(crashCode)
        self.assertFalse(proc.crashed, "our own kill is not a crash")

    def _readPid(self, proc):
        data = b""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            out, _err, _done = proc.pump(0.05)
            data += out
            if b"\n" in data:
                return int(data.split()[0])

        self.fail("the child did not report its grandchild pid")

    def _waitGone(self, pid, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not processExists(pid):
                return True
            time.sleep(0.1)
        return not processExists(pid)


class _FakeProc:
    def __init__(self, code):
        self.returncode = code

    def poll(self):
        return self.returncode


TREE_CODE = (
    "import subprocess, sys, time\n"
    "flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)\n"
    "child = subprocess.Popen(\n"
    "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
    "    creationflags=flags)\n"
    "print(child.pid, flush=True)\n"
    "time.sleep(60)\n"
)


def processExists(pid):
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            kernel32.GetExitCodeProcess(
                ctypes.c_void_p(handle), ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
