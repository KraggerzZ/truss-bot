"""Unit tests for movie-night logic: 'when' parsing, vote tallying, TMDb
candidate fetching (with the HTTP layer faked), and embed building.

Run from the project root:  .venv/bin/python -m unittest discover tests
"""

import unittest
from datetime import datetime, timedelta, timezone

import movie_night
from movie_night import (
    Candidate,
    MovieError,
    MovieVote,
    build_vote_embed,
    build_winner_embed,
    compute_winner,
    fetch_candidates,
    fetch_extras,
    parse_when,
    suggest_default_when,
)

# A fixed "now": Wednesday 2026-12-16 14:00 UTC (aware).
NOW = datetime(2026, 12, 16, 14, 0, tzinfo=timezone.utc)


def _cand(tmdb_id, title, popularity=100.0, rating=7.0, year="2024"):
    return Candidate(
        tmdb_id=tmdb_id, title=title, year=year, rating=rating,
        overview="A synopsis.", popularity=popularity,
        url=f"https://www.themoviedb.org/movie/{tmdb_id}",
    )


class TestParseWhen(unittest.TestCase):
    def test_weekday_with_time(self):
        # Next Friday from Wed 14:00 -> Fri 21:00
        self.assertEqual(parse_when("friday 9pm", NOW),
                         datetime(2026, 12, 18, 21, 0, tzinfo=timezone.utc))

    def test_weekday_abbrev_and_24h(self):
        self.assertEqual(parse_when("fri 21:00", NOW),
                         datetime(2026, 12, 18, 21, 0, tzinfo=timezone.utc))

    def test_next_prefix_ignored(self):
        self.assertEqual(parse_when("next friday 9pm", NOW),
                         datetime(2026, 12, 18, 21, 0, tzinfo=timezone.utc))

    def test_tomorrow_bare_hour_reads_as_pm(self):
        # Bare 1-12 without am/pm is read as PM (movie-night convention).
        self.assertEqual(parse_when("tomorrow 8", NOW),
                         datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc))

    def test_iso_date(self):
        self.assertEqual(parse_when("2026-12-19 21:00", NOW),
                         datetime(2026, 12, 19, 21, 0, tzinfo=timezone.utc))

    def test_today_future_time(self):
        self.assertEqual(parse_when("today 9pm", NOW),
                         datetime(2026, 12, 16, 21, 0, tzinfo=timezone.utc))

    def test_today_past_time_rolls_to_tomorrow(self):
        self.assertEqual(parse_when("today 9am", NOW),
                         datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc))

    def test_bare_time_no_date_future(self):
        self.assertEqual(parse_when("9pm", NOW),
                         datetime(2026, 12, 16, 21, 0, tzinfo=timezone.utc))

    def test_bare_time_no_date_past_rolls_to_tomorrow(self):
        self.assertEqual(parse_when("10am", NOW),
                         datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))

    def test_noon_past_rolls(self):
        self.assertEqual(parse_when("noon", NOW),
                         datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc))

    def test_midnight(self):
        self.assertEqual(parse_when("midnight", NOW),
                         datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc))

    def test_sat_with_minutes(self):
        self.assertEqual(parse_when("saturday at 7:30pm", NOW),
                         datetime(2026, 12, 19, 19, 30, tzinfo=timezone.utc))

    def test_no_time_defaults_to_8pm(self):
        self.assertEqual(parse_when("friday", NOW),
                         datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc))

    def test_past_iso_date_rejected(self):
        with self.assertRaises(MovieError):
            parse_when("2026-12-01 20:00", NOW)

    def test_invalid_iso_date_rejected(self):
        with self.assertRaises(MovieError):
            parse_when("2026-13-45 20:00", NOW)

    def test_empty_rejected(self):
        with self.assertRaises(MovieError):
            parse_when("   ", NOW)

    def test_result_always_in_future(self):
        result = parse_when("friday 9pm", NOW)
        self.assertGreater(result, NOW)

    def test_suggest_default_is_friday_evening(self):
        suggested = suggest_default_when(NOW)
        self.assertIn("friday", suggested)


class TestVoteTally(unittest.TestCase):
    def _vote(self, votes=None):
        vote = MovieVote(
            guild_id=1, channel_id=2, started_by=3, started_by_name="tester",
            genre=None,
            candidates=[_cand(1, "Alpha", popularity=500),
                        _cand(2, "Beta", popularity=900),
                        _cand(3, "Gamma", popularity=100)],
        )
        vote.votes = votes or {}
        return vote

    def test_no_votes_no_winner(self):
        self.assertIsNone(compute_winner(self._vote()))

    def test_clear_winner(self):
        vote = self._vote({10: 0, 20: 0, 30: 0, 40: 1})
        self.assertEqual(compute_winner(vote), 0)

    def test_counts(self):
        vote = self._vote({10: 0, 20: 1, 30: 2, 40: 0})
        self.assertEqual(vote.counts(), [2, 1, 1])
        self.assertEqual(vote.total_votes(), 4)

    def test_tie_breaks_toward_popularity(self):
        # Beta (id 2) is more popular than Alpha (id 1); tie -> Beta.
        vote = self._vote({10: 0, 20: 1})
        self.assertEqual(compute_winner(vote), 1)

    def test_tie_same_popularity_lowest_index(self):
        vote = MovieVote(
            guild_id=1, channel_id=2, started_by=3, started_by_name="t",
            genre=None,
            candidates=[_cand(1, "A", popularity=100), _cand(2, "B", popularity=100)],
        )
        vote.votes = {10: 0, 20: 1}
        self.assertEqual(compute_winner(vote), 0)


class FakeTMDb:
    """Stands in for movie_night._tmdb_get: canned responses per endpoint."""

    def __init__(self, responses):
        # responses: dict path-prefix -> list of payloads (popped in order)
        self.responses = {k: list(v) for k, v in responses.items()}
        self.calls = []

    async def __call__(self, api_key, path, params=None):
        self.calls.append((path, params or {}))
        # Longest prefix first: '/movie/1' must not swallow '/movie/1/videos'.
        for prefix in sorted(self.responses, key=len, reverse=True):
            if path.startswith(prefix):
                payloads = self.responses[prefix]
                if not payloads:
                    raise AssertionError(f"no canned response left for {path}")
                return payloads.pop(0)
        raise AssertionError(f"unexpected path {path}")


def _movie_entry(mid, title, release="2024-05-01", votes=1000, rating=7.5,
                 popularity=500.0):
    return {
        "id": mid, "title": title, "release_date": release,
        "vote_average": rating, "vote_count": votes, "popularity": popularity,
        "overview": "Synopsis text.",
    }


class TestFetchCandidates(unittest.TestCase):
    def test_unknown_genre_rejected(self):
        async def run():
            with self.assertRaises(MovieError):
                await fetch_candidates("fake-key", "Cooking")
        import asyncio
        asyncio.run(run())

    def test_genre_filters_unreleased_and_dedupes(self):
        page1 = {"results": [
            _movie_entry(1, "Released One"),
            _movie_entry(2, "Future Movie", release="2027-01-01"),  # filtered
            _movie_entry(1, "Released One"),                        # dupe id
            _movie_entry(3, "Released Two"),
            _movie_entry(4, "Released Three"),
            _movie_entry(5, "Released Four"),
            _movie_entry(6, "Released Five"),
        ]}
        fake = FakeTMDb({"/discover/movie": [page1]})
        orig = movie_night._tmdb_get
        movie_night._tmdb_get = fake
        try:
            import asyncio
            cands = asyncio.run(fetch_candidates("fake-key", "Horror"))
        finally:
            movie_night._tmdb_get = orig
        titles = [c.title for c in cands]
        self.assertNotIn("Future Movie", titles)
        self.assertEqual(len(titles), len(set(titles)))  # no dupes
        self.assertEqual(len(cands), 5)

    def test_genre_relaxes_vote_filter_when_thin(self):
        thin = {"results": [_movie_entry(1, "Only One", votes=50)]}
        fat = {"results": [_movie_entry(i, f"Movie {i}") for i in range(1, 7)]}
        fake = FakeTMDb({"/discover/movie": [thin, fat]})
        orig = movie_night._tmdb_get
        movie_night._tmdb_get = fake
        try:
            import asyncio
            cands = asyncio.run(fetch_candidates("fake-key", "Comedy"))
        finally:
            movie_night._tmdb_get = orig
        self.assertEqual(len(cands), 6)
        # First call used the strict filter, second relaxed it.
        self.assertEqual(fake.calls[0][1]["vote_count.gte"], 300)
        self.assertEqual(fake.calls[1][1]["vote_count.gte"], 100)

    def test_trending_filters_low_vote_count(self):
        page = {"results": [
            _movie_entry(1, "Hot One", votes=5000),
            _movie_entry(2, "Niche", votes=10),   # filtered out
            _movie_entry(3, "Hot Two", votes=800),
        ]}
        fake = FakeTMDb({"/trending/movie/week": [page]})
        orig = movie_night._tmdb_get
        movie_night._tmdb_get = fake
        try:
            import asyncio
            cands = asyncio.run(fetch_candidates("fake-key", None))
        finally:
            movie_night._tmdb_get = orig
        self.assertEqual([c.title for c in cands], ["Hot One", "Hot Two"])


class TestFetchExtras(unittest.TestCase):
    def test_prefers_official_trailer(self):
        details = {"runtime": 121, "poster_path": "/abc.jpg"}
        videos = {"results": [
            {"site": "YouTube", "type": "Clip", "key": "clipkey"},
            {"site": "Vimeo", "type": "Trailer", "key": "nope"},
            {"site": "YouTube", "type": "Trailer", "key": "trailerkey"},
        ]}
        fake = FakeTMDb({"/movie/1": [details], "/movie/1/videos": [videos]})
        orig = movie_night._tmdb_get
        movie_night._tmdb_get = fake
        try:
            import asyncio
            extras = asyncio.run(fetch_extras("fake-key", _cand(1, "X")))
        finally:
            movie_night._tmdb_get = orig
        self.assertEqual(extras["runtime"], 121)
        self.assertEqual(extras["poster"], movie_night.TMDB_IMG + "/abc.jpg")
        self.assertEqual(extras["trailer"],
                         "https://www.youtube.com/watch?v=trailerkey")

    def test_missing_data_is_best_effort(self):
        fake = FakeTMDb({"/movie/1": [{}], "/movie/1/videos": [{"results": []}]})
        orig = movie_night._tmdb_get
        movie_night._tmdb_get = fake
        try:
            import asyncio
            extras = asyncio.run(fetch_extras("fake-key", _cand(1, "X")))
        finally:
            movie_night._tmdb_get = orig
        self.assertEqual(extras, {"runtime": None, "poster": None, "trailer": None})


class TestEmbeds(unittest.TestCase):
    def _vote(self):
        vote = MovieVote(
            guild_id=1, channel_id=2, started_by=3, started_by_name="tester",
            genre="Horror",
            candidates=[_cand(1, "Alpha"), _cand(2, "Beta", rating=8.1)],
            end_time=NOW + timedelta(hours=24),
        )
        vote.votes = {10: 0, 20: 1, 30: 1}
        return vote

    def test_vote_embed_shows_candidates_and_counts(self):
        embed = build_vote_embed(self._vote())
        self.assertIn("Alpha", embed.description)
        self.assertIn("Beta", embed.description)
        self.assertIn("1 vote", embed.description)   # Alpha: one vote
        self.assertIn("2 votes", embed.description)  # Beta: two votes
        self.assertIn("Horror", embed.description)

    def test_winner_embed_shows_details(self):
        vote = self._vote()
        winner = vote.candidates[1]
        extras = {"runtime": 100, "poster": None,
                  "trailer": "https://youtu.be/x"}
        embed = build_winner_embed(vote, winner, extras)
        self.assertIn("Beta", embed.title)
        self.assertIn("8.1/10", str(embed.description) + str(
            [f.value for f in embed.fields]))
        self.assertTrue(any("Trailer" in f.name or "Links" in f.name
                            for f in embed.fields))


class TestParseWhenEdgeCases(unittest.TestCase):
    """Bare 24h-hour tokens must default to noon, never midnight."""

    def test_bare_12_resolves_to_noon(self):
        result = parse_when("friday 12", NOW)
        self.assertEqual(result, datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(result.hour, 12)
        self.assertEqual(result.day, 18)


if __name__ == "__main__":
    unittest.main()