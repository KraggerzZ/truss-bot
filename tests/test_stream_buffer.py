"""Tests for BufferedStreamAudio (live radio jitter buffer)."""

import unittest

import bot as botmod
from bot import BufferedStreamAudio, _STREAM_FRAME_SIZE


class TestBufferedStreamAudio(unittest.TestCase):
    def setUp(self):
        self._old_prefill = botmod._STREAM_PREFILL_FRAMES
        botmod._STREAM_PREFILL_FRAMES = 2

    def tearDown(self):
        botmod._STREAM_PREFILL_FRAMES = self._old_prefill

    def test_frame_shape_and_drain(self):
        import io
        import threading

        class _FakeProc:
            stdout = io.BytesIO(b"\x01" * (_STREAM_FRAME_SIZE * 4))
            def kill(self): pass

        audio = BufferedStreamAudio.__new__(BufferedStreamAudio)
        import collections
        audio._process = _FakeProc()
        audio._cond = threading.Condition()
        audio._frames = collections.deque()
        audio._stopped = False
        audio._producer_done = False
        audio._prefilled = False
        audio._thread = threading.Thread(target=audio._produce, daemon=True)
        audio._thread.start()
        try:
            for _ in range(4):
                self.assertEqual(audio.read(), b"\x01" * _STREAM_FRAME_SIZE)
            self.assertEqual(audio.read(), b"")
        finally:
            audio.cleanup()


import threading
import types


class _StreamFlags:
    def __init__(self):
        self.killed = False
        self.stdout_closed = False
        self.wait_called = False


class _FakeStdout:
    def __init__(self, flags):
        self._flags = flags

    def close(self):
        self._flags.stdout_closed = True


class _FakeProc:
    def __init__(self, flags):
        self._flags = flags
        self.stdout = _FakeStdout(flags)
        self.returncode = None

    def poll(self):
        return None

    def kill(self):
        self._flags.killed = True

    def wait(self, timeout=None):
        self._flags.wait_called = True


class TestStreamCleanup(unittest.TestCase):
    """Cleanup must close the pipe and reap the helper, never just drop it."""

    def test_cleanup_closes_stdout_and_waits(self):
        flags = _StreamFlags()
        proc = _FakeProc(flags)

        audio = BufferedStreamAudio.__new__(BufferedStreamAudio)
        audio._process = proc
        audio._cond = threading.Condition()
        audio._stopped = False
        audio._thread = threading.current_thread()

        audio.cleanup()

        self.assertTrue(flags.killed)
        self.assertTrue(flags.stdout_closed)
        self.assertTrue(flags.wait_called)

    def test_kill_stream_proc_closes_stdout_and_waits(self):
        flags = _StreamFlags()
        track = types.SimpleNamespace(stream_proc=_FakeProc(flags))

        botmod._kill_stream_proc(track)

        self.assertTrue(flags.killed)
        self.assertTrue(flags.stdout_closed)
        self.assertTrue(flags.wait_called)
        self.assertIsNone(track.stream_proc)


if __name__ == "__main__":
    unittest.main()
