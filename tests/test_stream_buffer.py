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


if __name__ == "__main__":
    unittest.main()
