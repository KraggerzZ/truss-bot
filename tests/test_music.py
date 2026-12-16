"""Offline tests for the music queue internals (no network, no Discord session).

Covers:
- the prefetch worker picking up tracks from a long playlist backlog
  (regression: it compared the whole undownloaded backlog against
  MAX_PREFETCH_AHEAD, so it never fired for playlists > 3 songs)
- the yt-dlp download fallback for deleted/private/region-locked videos

Run from the project root:  .venv/bin/python -m unittest discover tests
"""

import asyncio
import os
import tempfile
import types
import unittest

import bot as botmod
from bot import GuildMusic, Track


class _FakeVoiceClient:
    def is_connected(self):
        return True


class _FakeGuild:
    name = "FakeGuild"
    voice_client = _FakeVoiceClient()


def _make_queue(n):
    return [
        Track(url=f"https://www.youtube.com/watch?v=id{i}", title=f"Song {i}",
              source="YouTube", requester="tester")
        for i in range(n)
    ]


class TestPrefetchGuard(unittest.IsolatedAsyncioTestCase):
    async def test_prefetches_from_long_backlog_and_caps_at_ahead(self):
        """With a 10-song backlog the worker must still prefetch, and must
        stop once MAX_PREFETCH_AHEAD tracks are downloaded-but-unplayed."""
        gm = GuildMusic(_FakeGuild())
        gm.queue.extend(_make_queue(10))

        downloaded = []

        async def fake_download(track):
            downloaded.append(track.title)
            return "/fake/path"

        orig_download = botmod.download_track_audio
        botmod.download_track_audio = fake_download
        task = asyncio.create_task(botmod.bot._prefetch_loop(gm))
        try:
            # Let the worker settle (downloads are instant here).
            await asyncio.sleep(0.3)
            cap = botmod.MAX_PREFETCH_AHEAD
            self.assertLess(cap, 10, "test assumes backlog > cap")
            # The first `cap` tracks must be downloaded; the rest untouched.
            for i in range(cap):
                self.assertTrue(gm.queue[i].filepath,
                                f"track {i} should have been prefetched")
            for i in range(cap, len(gm.queue)):
                self.assertIsNone(gm.queue[i].dl_future,
                                  f"track {i} should not be in flight")
                self.assertIsNone(gm.queue[i].filepath)
        finally:
            botmod.download_track_audio = orig_download
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


class TestUnavailableFallback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".webm", delete=False)
        self.tmp.write(b"fake audio")
        self.tmp.close()
        self.calls = []
        outer = self

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                outer.calls.append(url)
                if url == "https://www.youtube.com/watch?v=deadid":
                    raise RuntimeError(
                        "ERROR: [youtube] deadid: Video unavailable. "
                        "This video is not available"
                    )
                return {
                    "webpage_url": "https://www.youtube.com/watch?v=altid",
                    "duration": 200,
                    "title": "Alt Match",
                    "requested_downloads": [{"filepath": outer.tmp.name}],
                }

        self._orig_ytdlp = botmod.yt_dlp
        botmod.yt_dlp = types.SimpleNamespace(YoutubeDL=FakeYDL)

    def tearDown(self):
        botmod.yt_dlp = self._orig_ytdlp
        os.unlink(self.tmp.name)

    def test_dead_video_falls_back_to_title_search(self):
        track = Track(url="https://www.youtube.com/watch?v=deadid",
                      title="Dead Song", source="YouTube")
        path = botmod._yt_download_sync(track)
        self.assertEqual(path, self.tmp.name)
        # Search fallback ran, and the track now links to the match.
        self.assertIn("ytsearch1:Dead Song", self.calls)
        self.assertEqual(track.url, "https://www.youtube.com/watch?v=altid")
        self.assertEqual(track.duration, 200)

    def test_network_error_does_not_trigger_fallback(self):
        outer = self

        class NetYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                outer.calls.append(url)
                raise RuntimeError("ERROR: unable to download webpage: [Errno -2] Name or service not known")

        botmod.yt_dlp = types.SimpleNamespace(YoutubeDL=NetYDL)
        track = Track(url="https://www.youtube.com/watch?v=deadid",
                      title="Dead Song", source="YouTube")
        with self.assertRaises(RuntimeError):
            botmod._yt_download_sync(track)
        self.assertEqual(self.calls, ["https://www.youtube.com/watch?v=deadid"])

    def test_untitled_track_does_not_fall_back(self):
        # Single videos queue with an empty title until download resolves it;
        # there is nothing to search for in that case.
        botmod.yt_dlp = types.SimpleNamespace(YoutubeDL=self._ydl_for_untitled())
        track = Track(url="https://www.youtube.com/watch?v=deadid",
                      title="", source="YouTube")
        with self.assertRaises(RuntimeError):
            botmod._yt_download_sync(track)

    def _ydl_for_untitled(self):
        outer = self

        class UntitledYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                outer.calls.append(url)
                raise RuntimeError(
                    "ERROR: [youtube] deadid: Video unavailable. "
                    "This video is not available"
                )

        return UntitledYDL


if __name__ == "__main__":
    unittest.main()