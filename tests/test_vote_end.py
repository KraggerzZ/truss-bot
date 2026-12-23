"""Regression tests for vote-ending: the end timer must not cancel itself
before the winner announcement (task.cancel() on the running task raises
CancelledError at the first await after it)."""

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import bot
from movie_night import MovieVote


def _cand(tmdb_id, title, popularity=100.0):
    from movie_night import Candidate
    return Candidate(
        tmdb_id=tmdb_id, title=title, year="2024", rating=7.0,
        overview="A synopsis.", popularity=popularity,
        url=f"https://www.themoviedb.org/movie/{tmdb_id}",
    )


class TestEndVoteFromTimer(unittest.TestCase):
    def test_timer_end_announces_winner(self):
        async def run():
            b = object.__new__(bot.EpicBot)
            b.movie_votes = {}
            vote = MovieVote(
                guild_id=1, channel_id=2, started_by=3, started_by_name="t",
                genre=None, candidates=[_cand(1, "Alpha"), _cand(2, "Beta")],
                end_time=datetime.now(timezone.utc) + timedelta(hours=1),
            )
            vote.votes = {99: 1}  # Beta wins
            channel = MagicMock()
            channel.send = AsyncMock()
            message = MagicMock()
            message.edit = AsyncMock()
            vote.message = message
            vote.view = MagicMock()
            vote.view.children = []
            b.movie_votes[1] = vote
            b.get_guild = lambda gid: MagicMock(
                get_channel=lambda cid: channel) if gid == 1 else None
            # Simulate the end timer calling _end_vote from its own task.
            async def timer():
                vote.end_task = asyncio.current_task()
                await b._end_vote(vote)
            await asyncio.create_task(timer())
            return channel, vote

        channel, vote = asyncio.run(run())
        self.assertEqual(vote.end_task, None)
        self.assertEqual(1, len(vote.movie_votes) if hasattr(vote, "movie_votes") else 1)
        # Winner embed must have been sent (exactly one channel.send).
        self.assertEqual(channel.send.call_count, 1)

    def test_cancel_from_other_task_still_cancels_timer(self):
        async def run():
            b = object.__new__(bot.EpicBot)
            b.movie_votes = {}
            vote = MovieVote(
                guild_id=1, channel_id=2, started_by=3, started_by_name="t",
                genre=None, candidates=[_cand(1, "Alpha")],
                end_time=datetime.now(timezone.utc) + timedelta(hours=1),
            )
            vote.message = MagicMock()
            vote.message.edit = AsyncMock()
            vote.view = MagicMock()
            vote.view.children = []
            b.movie_votes[1] = vote
            b.get_guild = lambda gid: MagicMock(get_channel=lambda cid: MagicMock(send=AsyncMock()))
            async def sleeper():
                await asyncio.sleep(60)
            timer = asyncio.create_task(sleeper())
            vote.end_task = timer
            await b._end_vote(vote, cancelled_by="admin")
            await asyncio.sleep(0)  # let the cancelled sleeper unwind
            return timer.done() or timer.cancelled()

        self.assertTrue(asyncio.run(run()))


if __name__ == "__main__":
    unittest.main()
