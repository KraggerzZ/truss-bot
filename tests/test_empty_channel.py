"""Tests for the empty-channel auto-leave timer (VOICE_EMPTY_SECONDS)."""

import asyncio
import types
import unittest

import bot as botmod
from bot import GuildMusic


class _Member:
    def __init__(self, id, bot=False):
        self.id = id
        self.bot = bot


class _FakeChannel:
    def __init__(self, members=()):
        self.members = list(members)


class _FakeVoiceClient:
    def __init__(self, members=()):
        self.channel = _FakeChannel(members)
        self.disconnected = False
        self._playing = False

    def is_connected(self):
        return not self.disconnected

    def is_playing(self):
        return self._playing

    def is_paused(self):
        return False

    def stop(self):
        self._playing = False

    async def disconnect(self, **kwargs):
        self.disconnected = True


class _FakeGuild:
    def __init__(self, members=()):
        self.id = 42
        self.name = "FakeGuild"
        self.voice_client = _FakeVoiceClient(members)


def _gm(members=()):
    return GuildMusic(_FakeGuild(members))


class TestHasListeners(unittest.TestCase):
    def setUp(self):
        self._orig_user = botmod.bot._connection.user
        botmod.bot._connection.user = types.SimpleNamespace(id=1)

    def tearDown(self):
        botmod.bot._connection.user = self._orig_user

    def test_human_present(self):
        gm = _gm([_Member(1, bot=True), _Member(2)])
        self.assertTrue(botmod.bot._channel_has_listeners(gm))

    def test_only_bots(self):
        gm = _gm([_Member(1, bot=True), _Member(99, bot=True)])
        self.assertFalse(botmod.bot._channel_has_listeners(gm))

    def test_no_voice_client(self):
        gm = _gm()
        gm.guild.voice_client = None
        self.assertFalse(botmod.bot._channel_has_listeners(gm))


class TestEmptyChannelTimer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig_user = botmod.bot._connection.user
        botmod.bot._connection.user = types.SimpleNamespace(id=1)
        self._orig_timeout = botmod.VOICE_EMPTY_SECONDS
        botmod.VOICE_EMPTY_SECONDS = 0.05

    async def asyncTearDown(self):
        botmod.VOICE_EMPTY_SECONDS = self._orig_timeout
        botmod.bot._connection.user = self._orig_user

    async def test_leaves_after_timeout_when_empty(self):
        gm = _gm([_Member(1, bot=True)])  # only the bot
        botmod.bot._schedule_empty_check(gm)
        self.assertIsNotNone(gm.empty_task)
        await asyncio.sleep(0.15)
        self.assertTrue(gm.guild.voice_client.disconnected)

    async def test_stays_when_listener_present(self):
        gm = _gm([_Member(1, bot=True), _Member(2)])
        botmod.bot._schedule_empty_check(gm)
        self.assertIsNone(gm.empty_task)
        await asyncio.sleep(0.1)
        self.assertFalse(gm.guild.voice_client.disconnected)

    async def test_listener_rejoining_cancels_timer(self):
        gm = _gm([_Member(1, bot=True)])
        botmod.bot._schedule_empty_check(gm)
        self.assertIsNotNone(gm.empty_task)
        gm.guild.voice_client.channel.members.append(_Member(2))
        botmod.bot._schedule_empty_check(gm)
        self.assertIsNone(gm.empty_task)
        await asyncio.sleep(0.1)
        self.assertFalse(gm.guild.voice_client.disconnected)

    async def test_recheck_before_leaving(self):
        """A listener who rejoins without a new schedule call still saves
        the channel: the timer re-checks occupancy before leaving."""
        gm = _gm([_Member(1, bot=True)])
        botmod.bot._schedule_empty_check(gm)
        await asyncio.sleep(0.02)
        gm.guild.voice_client.channel.members.append(_Member(2))
        await asyncio.sleep(0.15)
        self.assertFalse(gm.guild.voice_client.disconnected)

    async def test_stops_playback_and_clears_queue(self):
        from bot import Track
        gm = _gm([_Member(1, bot=True)])
        gm.guild.voice_client._playing = True
        gm.current = Track(url="x", title="Song", source="YouTube")
        gm.queue.append(Track(url="y", title="Next", source="YouTube"))
        botmod.bot._schedule_empty_check(gm)
        await asyncio.sleep(0.15)
        self.assertIsNone(gm.current)
        self.assertEqual(len(gm.queue), 0)
        self.assertFalse(gm.guild.voice_client._playing)
        self.assertTrue(gm.no_linger)


if __name__ == "__main__":
    unittest.main()
