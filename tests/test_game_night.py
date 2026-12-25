"""Unit tests for game-night logic: candidate fetching (HTTP faked), browser
mode, vote tallying, and embed building.

Run from the project root:  .venv/bin/python -m unittest discover tests
"""

import asyncio
import unittest
from datetime import datetime, timedelta, timezone

import game_night
from game_night import (
    BROWSER_GAMES,
    GAME_GENRES,
    GAME_MODES,
    GameCandidate,
    GameError,
    GameVote,
    build_vote_embed,
    build_winner_embed,
    compute_winner,
    fetch_candidates,
    fetch_extras,
)

# A fixed "now": Wednesday 2026-12-16 14:00 UTC (aware).
NOW = datetime(2026, 12, 16, 14, 0, tzinfo=timezone.utc)


def _cand(name, rating=4.0, ratings=100, browser=False, url="https://x"):
    return GameCandidate(
        rawg_id=hash(name) % 10000, name=name, year="2024", rating=rating,
        ratings_count=ratings, blurb="", url=url, browser=browser,
    )


class FakeRAWG:
    """Stands in for game_night._rawg_get: canned responses per path prefix."""

    def __init__(self, responses):
        self.responses = {k: list(v) for k, v in responses.items()}
        self.calls = []

    async def __call__(self, api_key, path, params=None):
        self.calls.append((path, params or {}))
        for prefix in sorted(self.responses, key=len, reverse=True):
            if path.startswith(prefix):
                payloads = self.responses[prefix]
                if not payloads:
                    raise AssertionError(f"no canned response left for {path}")
                return payloads.pop(0)
        raise AssertionError(f"unexpected path {path}")


def _game_entry(gid, name, rating=4.2, ratings=500, released="2024-05-01",
                tags=None):
    return {
        "id": gid, "name": name, "released": released, "rating": rating,
        "ratings_count": ratings, "permalink": f"https://rawg.io/games/{gid}",
        "background_image": "https://img/x.jpg",
        "tags": tags if tags is not None else [{"name": "Co-op"}],
        "parent_platforms": [{"platform": {"name": "PC"}}],
        "website": "https://example.com",
    }


class TestModes(unittest.TestCase):
    def test_unknown_mode_rejected(self):
        async def run():
            with self.assertRaises(GameError):
                await fetch_candidates("fake-key", "battle-royale")
        asyncio.run(run())

    def test_unknown_genre_rejected(self):
        async def run():
            with self.assertRaises(GameError):
                await fetch_candidates("fake-key", "coop", genre="Cooking")
        asyncio.run(run())

    def test_missing_key_message_mentions_browser_mode(self):
        async def run():
            with self.assertRaises(GameError) as ctx:
                await fetch_candidates(None, "coop")
            return str(ctx.exception)
        message = asyncio.run(run()).lower()
        self.assertIn("browser", message)

    def test_all_modes_and_genres_have_choices(self):
        for key in ("coop", "party", "surprise", "browser"):
            self.assertIn(key, GAME_MODES)
        self.assertTrue(GAME_GENRES)


class TestFetchCandidates(unittest.TestCase):
    def test_coop_resolves_tag_and_filters_low_rating(self):
        page = {"results": [
            _game_entry(1, "Good Coop", rating=4.5, ratings=800),
            _game_entry(2, "Junk", rating=2.1, ratings=900),   # low rating
            _game_entry(3, "Niche Coop", rating=4.0, ratings=5),  # low count
            _game_entry(1, "Good Coop", rating=4.5, ratings=800),  # dupe id
            _game_entry(4, "Also Coop", rating=3.8, ratings=200),
            _game_entry(5, "More Coop", rating=4.1, ratings=150),
        ]}
        tags = {"results": [{"id": 6, "slug": "co-op", "language": "eng",
                             "name": "Co-op"}]}
        fake = FakeRAWG({"/tags": [tags], "/games": [page, page, page]})
        orig_get, orig_tag = game_night._rawg_get, game_night._resolve_tag
        game_night._rawg_get = fake
        game_night._tag_cache.clear()
        try:
            cands = asyncio.run(fetch_candidates("fake-key", "coop"))
        finally:
            game_night._rawg_get, game_night._resolve_tag = orig_get, orig_tag
            game_night._tag_cache.clear()
        names = [c.name for c in cands]
        self.assertNotIn("Junk", names)
        self.assertIn("Good Coop", names)
        # After the floors relax to 0, the low-count game is admitted too.
        self.assertIn("Niche Coop", names)
        self.assertEqual(len(names), len(set(names)))  # deduped
        # Tag was resolved to its id and sent to /games.
        games_calls = [p for path, p in fake.calls if path == "/games"]
        self.assertEqual(games_calls[0]["tags"], "6")
        self.assertEqual(games_calls[0]["ordering"], "-rating")

    def test_relaxes_ratings_floor_when_thin(self):
        thin = {"results": [_game_entry(1, "Only One", ratings=40)]}
        fat = {"results": [_game_entry(i, f"Game {i}", ratings=120)
                           for i in range(2, 8)]}
        tags = {"results": [{"id": 6, "slug": "co-op", "language": "eng"}]}
        fake = FakeRAWG({"/tags": [tags], "/games": [thin, fat]})
        orig = game_night._rawg_get
        game_night._rawg_get = fake
        game_night._tag_cache.clear()
        try:
            cands = asyncio.run(fetch_candidates("fake-key", "coop"))
        finally:
            game_night._rawg_get = orig
            game_night._tag_cache.clear()
        self.assertEqual(len(cands), 6)

    def test_surprise_uses_no_tag(self):
        page = {"results": [_game_entry(i, f"Hit {i}", ratings=600)
                            for i in range(1, 7)]}
        fake = FakeRAWG({"/games": [page]})
        orig = game_night._rawg_get
        game_night._rawg_get = fake
        try:
            cands = asyncio.run(fetch_candidates("fake-key", "surprise"))
        finally:
            game_night._rawg_get = orig
        self.assertEqual(len(cands), 6)
        self.assertNotIn("tags", fake.calls[0][1])
        # Surprise orders by -added (mainstream picks), not -rating.
        self.assertEqual(fake.calls[0][1]["ordering"], "-added")


class TestBrowserMode(unittest.TestCase):
    def test_browser_picks_from_curated_list_without_key(self):
        cands = asyncio.run(fetch_candidates(None, "browser"))
        self.assertLessEqual(len(cands), 8)
        self.assertGreaterEqual(len(cands), 5)
        urls = [c.url for c in cands]
        self.assertEqual(len(urls), len(set(urls)))  # no dupes
        curated = {g["url"] for g in BROWSER_GAMES}
        for u in urls:
            self.assertIn(u, curated)
        self.assertTrue(all(c.browser for c in cands))
        self.assertTrue(all(c.blurb for c in cands))

    def test_curated_links_are_https(self):
        for g in BROWSER_GAMES:
            self.assertTrue(g["url"].startswith("https://"), g["name"])


class TestVoteTally(unittest.TestCase):
    def _vote(self, votes=None):
        vote = GameVote(
            guild_id=1, channel_id=2, started_by=3, started_by_name="tester",
            mode="coop", genre=None,
            candidates=[_cand("Alpha", rating=3.5),
                        _cand("Beta", rating=4.5),
                        _cand("Gamma", rating=4.5)],
        )
        vote.votes = votes or {}
        return vote

    def test_no_votes_no_winner(self):
        self.assertIsNone(compute_winner(self._vote()))

    def test_clear_winner(self):
        vote = self._vote({10: 2, 20: 2, 30: 0})
        self.assertEqual(compute_winner(vote), 2)

    def test_tie_breaks_toward_higher_rating(self):
        # Beta and Gamma tie on votes; Beta rates higher -> Beta.
        vote = self._vote({10: 1, 20: 1})
        self.assertEqual(compute_winner(vote), 1)

    def test_tie_same_rating_lowest_index(self):
        vote = GameVote(
            guild_id=1, channel_id=2, started_by=3, started_by_name="t",
            mode="coop", genre=None,
            candidates=[_cand("A", rating=4.0), _cand("B", rating=4.0)],
        )
        vote.votes = {10: 0, 20: 1}
        self.assertEqual(compute_winner(vote), 0)

    def test_counts(self):
        vote = self._vote({10: 0, 20: 1, 30: 2})
        self.assertEqual(vote.counts(), [1, 1, 1])
        self.assertEqual(vote.total_votes(), 3)


class TestFetchExtras(unittest.TestCase):
    def test_browser_candidate_skips_api(self):
        extras = asyncio.run(fetch_extras("k", _cand("X", browser=True)))
        self.assertEqual(extras, {"description": None, "screenshots": [],
                                  "website": None})

    def test_strips_html_and_caps_length(self):
        details = {"description": "<p>Hello   <b>world</b></p>",
                   "website": "https://example.com",
                   "short_screenshots": [{"image": "https://s/1.jpg"}]}
        fake = FakeRAWG({"/games/": [details]})
        orig = game_night._rawg_get
        game_night._rawg_get = fake
        try:
            extras = asyncio.run(fetch_extras("k", _cand("X")))
        finally:
            game_night._rawg_get = orig
        self.assertEqual(extras["description"], "Hello world")
        self.assertEqual(extras["website"], "https://example.com")
        self.assertEqual(extras["screenshots"], ["https://s/1.jpg"])


class TestEmbeds(unittest.TestCase):
    def _vote(self):
        vote = GameVote(
            guild_id=1, channel_id=2, started_by=3, started_by_name="tester",
            mode="coop", genre="Puzzle",
            candidates=[_cand("Alpha"), _cand("Beta", rating=4.6)],
            end_time=NOW + timedelta(hours=24),
        )
        vote.votes = {10: 0, 20: 1, 30: 1}
        return vote

    def test_vote_embed_shows_candidates_and_counts(self):
        embed = build_vote_embed(self._vote())
        self.assertIn("Alpha", embed.description)
        self.assertIn("Beta", embed.description)
        self.assertIn("1 vote", embed.description)
        self.assertIn("2 votes", embed.description)
        self.assertIn("Co-op", embed.description)
        self.assertIn("Puzzle", embed.description)

    def test_winner_embed_shows_details_and_attribution(self):
        vote = self._vote()
        winner = vote.candidates[1]
        extras = {"description": "Nice game.", "screenshots": [],
                  "website": "https://example.com"}
        embed = build_winner_embed(vote, winner, extras)
        self.assertIn("Beta", embed.title)
        self.assertIn("4.6/5", str([f.value for f in embed.fields]))
        self.assertTrue(any("RAWG" in f.value or "Links" in f.name
                            for f in embed.fields))
        self.assertIn("RAWG", embed.footer.text)  # attribution required

    def test_browser_winner_embed_has_play_link(self):
        vote = GameVote(
            guild_id=1, channel_id=2, started_by=3, started_by_name="t",
            mode="browser", genre=None,
            candidates=[game_night._browser_candidate(BROWSER_GAMES[0])],
        )
        vote.votes = {10: 0}
        embed = build_winner_embed(vote, vote.candidates[0],
                                   {"description": None, "screenshots": [],
                                    "website": None})
        self.assertTrue(any("Play in browser" in f.value
                            for f in embed.fields))
        self.assertIn("browser games", embed.footer.text)


class TestGameNightFixes(unittest.TestCase):
    """Transient upstream failures must never poison the tag cache."""

    def test_resolve_tag_does_not_cache_transient_error(self):
        game_night._tag_cache.clear()
        calls = {"n": 0}

        async def fake_rawg_get(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise GameError("boom")
            return {"results": [{"id": 6, "slug": "co-op", "language": "eng"}]}

        original_rawg_get = game_night._rawg_get
        game_night._rawg_get = fake_rawg_get
        try:
            first = asyncio.run(game_night._resolve_tag("k", "co-op"))
            self.assertEqual(first, "co-op")
            self.assertNotIn("co-op", game_night._tag_cache)

            second = asyncio.run(game_night._resolve_tag("k", "co-op"))
            self.assertEqual(second, 6)
            self.assertEqual(game_night._tag_cache["co-op"], 6)
        finally:
            game_night._rawg_get = original_rawg_get
            game_night._tag_cache.clear()

    def test_normalize_candidate_slug_fallback(self):
        cand = game_night._normalize_candidate(
            {"id": 9, "name": "Test", "slug": "test-game"}
        )
        self.assertEqual(cand.url, "https://rawg.io/games/test-game")

    def test_build_winner_embed_empty_url(self):
        cand = GameCandidate(
            rawg_id=9,
            name="NoUrl",
            year="2024",
            rating=4.0,
            ratings_count=10,
            blurb="",
            url="",
        )
        vote = GameVote(
            guild_id=1,
            channel_id=2,
            started_by=3,
            started_by_name="t",
            mode="coop",
            genre=None,
            candidates=[cand],
            votes={10: 0},
        )
        embed = build_winner_embed(
            vote,
            cand,
            {"description": "d", "screenshots": [], "website": None},
        )
        self.assertFalse(embed.url)
        for field in embed.fields:
            self.assertNotIn("]( )", field.value)
            self.assertNotIn("]()", field.value)
            self.assertNotIn("[](", field.value)


if __name__ == "__main__":
    unittest.main()