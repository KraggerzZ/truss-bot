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


class TestCacheHelpers(unittest.TestCase):
    def test_video_id_from_url(self):
        self.assertEqual(
            botmod._video_id_from_url("https://www.youtube.com/watch?v=cimoNqiulUE"),
            "cimoNqiulUE")
        self.assertEqual(
            botmod._video_id_from_url("https://youtu.be/cimoNqiulUE?t=10"),
            "cimoNqiulUE")
        self.assertEqual(
            botmod._video_id_from_url("https://www.youtube.com/shorts/cimoNqiulUE"),
            "cimoNqiulUE")
        self.assertEqual(
            botmod._video_id_from_url("https://www.youtube.com/embed/cimoNqiulUE"),
            "cimoNqiulUE")
        self.assertIsNone(botmod._video_id_from_url("https://example.com/watch?v=short"))
        self.assertIsNone(botmod._video_id_from_url(""))

    def test_is_cache_file(self):
        self.assertTrue(botmod._is_cache_file("/x/cimoNqiulUE.webm"))
        self.assertTrue(botmod._is_cache_file("cimoNqiulUE.m4a"))
        self.assertFalse(botmod._is_cache_file("/x/abc123.webm"))
        self.assertFalse(botmod._is_cache_file("/x/deadbeef_cimoNqiulUE.webm"))
        self.assertFalse(botmod._is_cache_file(None))

    def test_cache_hit_skips_yt_dlp(self):
        """A cached file (plus sidecar) is returned without touching yt-dlp."""
        with tempfile.TemporaryDirectory() as td:
            orig_dir, orig_ydlp = botmod.AUDIO_CACHE_DIR, botmod.yt_dlp
            botmod.AUDIO_CACHE_DIR = __import__("pathlib").Path(td)
            try:
                path = botmod.AUDIO_CACHE_DIR / "cimoNqiulUE.webm"
                path.write_bytes(b"fake audio")
                (botmod.AUDIO_CACHE_DIR / "cimoNqiulUE.json").write_text(
                    '{"title": "Headlines", "duration": 236}')
                botmod.yt_dlp = None  # would crash if called
                track = Track(url="https://www.youtube.com/watch?v=cimoNqiulUE",
                              title="", source="YouTube")
                self.assertEqual(botmod._yt_download_sync(track), str(path))
                self.assertEqual(track.title, "Headlines")
                self.assertEqual(track.duration, 236)
            finally:
                botmod.AUDIO_CACHE_DIR, botmod.yt_dlp = orig_dir, orig_ydlp

    def test_cache_lookup_miss(self):
        with tempfile.TemporaryDirectory() as td:
            orig_dir = botmod.AUDIO_CACHE_DIR
            botmod.AUDIO_CACHE_DIR = __import__("pathlib").Path(td)
            try:
                track = Track(url="https://www.youtube.com/watch?v=cimoNqiulUE",
                              title="x", source="YouTube")
                self.assertIsNone(botmod._cache_lookup(track))
            finally:
                botmod.AUDIO_CACHE_DIR = orig_dir

    def test_eviction_drops_oldest_over_cap(self):
        with tempfile.TemporaryDirectory() as td:
            orig_dir, orig_cap = botmod.AUDIO_CACHE_DIR, botmod.AUDIO_CACHE_MAX_BYTES
            botmod.AUDIO_CACHE_DIR = __import__("pathlib").Path(td)
            botmod.AUDIO_CACHE_MAX_BYTES = 10
            try:
                old = botmod.AUDIO_CACHE_DIR / "AAAAAAAAAAA.webm"
                old.write_bytes(b"0123456789")
                os.utime(old, (0, 0))  # old enough to evict
                keep = botmod.AUDIO_CACHE_DIR / "BBBBBBBBBBB.webm"
                keep.write_bytes(b"0123456789")
                botmod._evict_audio_cache(protect=str(keep))
                self.assertFalse(old.exists())
                self.assertTrue(keep.exists())
            finally:
                botmod.AUDIO_CACHE_DIR, botmod.AUDIO_CACHE_MAX_BYTES = orig_dir, orig_cap

    def test_delete_track_file_preserves_cache(self):
        with tempfile.TemporaryDirectory() as td:
            cached = os.path.join(td, "cimoNqiulUE.webm")
            stray = os.path.join(td, "abc123.webm")
            open(cached, "wb").close()
            open(stray, "wb").close()
            botmod.bot._delete_track_file(Track(url="x", title="t", source="YouTube",
                                               filepath=cached))
            botmod.bot._delete_track_file(Track(url="x", title="t", source="YouTube",
                                               filepath=stray))
            self.assertTrue(os.path.exists(cached))
            self.assertFalse(os.path.exists(stray))


class TestStreamGuards(unittest.IsolatedAsyncioTestCase):
    async def test_stream_skips_untitled_or_inflight(self):
        # Untitled single links need a real download to learn the title.
        self.assertIsNone(await botmod._try_stream_track(
            Track(url="https://www.youtube.com/watch?v=cimoNqiulUE", title="",
                  source="YouTube")))
        # Already on disk: use the file.
        self.assertIsNone(await botmod._try_stream_track(
            Track(url="https://www.youtube.com/watch?v=cimoNqiulUE", title="x",
                  source="YouTube", filepath="/fake/path")))
        # Prefetch already downloading this track: reuse it.
        track = Track(url="https://www.youtube.com/watch?v=cimoNqiulUE", title="x",
                      source="YouTube")
        track.dl_future = asyncio.Future()
        self.assertIsNone(await botmod._try_stream_track(track))


class TestStreamGraceFallback(unittest.IsolatedAsyncioTestCase):
    async def test_exited_proc_falls_back(self):
        """A yt-dlp pipe that exits within the grace window is not played;
        _try_stream_track returns None so the download path (with its
        dead-video fallback) can handle it."""
        class FakeProc:
            def __init__(self):
                self.stdout = __import__("io").BytesIO(b"")
                self.killed = False

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def kill(self):
                self.killed = True

        orig_spawn = botmod._spawn_stream_proc
        botmod._spawn_stream_proc = lambda url: FakeProc()
        try:
            track = Track(url="https://www.youtube.com/watch?v=cimoNqiulUE",
                          title="Headlines", source="YouTube")
            self.assertIsNone(await botmod._try_stream_track(track))
            self.assertIsNone(track.stream_proc)
        finally:
            botmod._spawn_stream_proc = orig_spawn


class TestPrefetchWithoutVoice(unittest.IsolatedAsyncioTestCase):
    async def test_prefetches_while_disconnected(self):
        """Prefetch must run even when the bot is not in a voice channel,
        so the first download overlaps the voice connect."""
        class DisconnectedGuild:
            name = "FakeGuild"
            voice_client = None

        gm = GuildMusic(DisconnectedGuild())
        gm.queue.extend(_make_queue(3))
        downloaded = []

        async def fake_download(track):
            downloaded.append(track.title)
            return "/fake/path"

        orig_download = botmod.download_track_audio
        botmod.download_track_audio = fake_download
        task = asyncio.create_task(botmod.bot._prefetch_loop(gm))
        try:
            await asyncio.sleep(0.3)
            self.assertEqual(downloaded, ["Song 0", "Song 1", "Song 2"])
        finally:
            botmod.download_track_audio = orig_download
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


if __name__ == "__main__":
    unittest.main()