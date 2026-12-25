"""Unit tests for the /torrent feature: apibay row normalization, the
safety filters (seeder floor, category, dedupe), relevance ranking,
magnet building, caching, and embed building. The HTTP layer is faked
by replacing game_torrents._apibay_get.

Run from the project root:  .venv/bin/python -m unittest discover tests
"""

import asyncio
import unittest

import game_torrents
from game_torrents import (
    TorrentError,
    TorrentHit,
    build_magnet,
    build_result_embed,
    fetch_torrents,
    format_size,
    rank_results,
)

HASH_A = "9AE692B382296F000D7330FA44B4DBB92C6C20CB"
HASH_B = "E5E2182D2142F689A34393F5A14D800071F4239F"


def _row(name, seeders=100, leechers=5, size=10 ** 9, info_hash=HASH_A,
         category="401", status="vip", added=1700000000, id="1"):
    """One raw apibay result row."""
    return {
        "id": id, "name": name, "info_hash": info_hash,
        "leechers": str(leechers), "seeders": str(seeders),
        "num_files": "3", "size": str(size), "username": "someone",
        "added": str(added), "status": status, "category": category,
        "imdb": "", "total_found": "1",
    }


def _run(coro):
    return asyncio.run(coro)


class TestNormalizeHit(unittest.TestCase):
    def test_placeholder_row_rejected(self):
        row = _row("No results returned", info_hash="0" * 40, id="0")
        self.assertIsNone(game_torrents._normalize_hit(row))

    def test_zero_hash_rejected(self):
        row = _row("Some Game", info_hash="0" * 40)
        self.assertIsNone(game_torrents._normalize_hit(row))

    def test_bad_hash_rejected(self):
        row = _row("Some Game", info_hash="not-a-hash")
        self.assertIsNone(game_torrents._normalize_hit(row))

    def test_zero_size_rejected(self):
        row = _row("Some Game", size=0)
        self.assertIsNone(game_torrents._normalize_hit(row))

    def test_empty_name_rejected(self):
        row = _row("   ")
        self.assertIsNone(game_torrents._normalize_hit(row))

    def test_valid_row_normalized(self):
        hit = game_torrents._normalize_hit(_row("Some Game", seeders=7))
        self.assertIsNotNone(hit)
        self.assertEqual(hit.name, "Some Game")
        self.assertEqual(hit.seeders, 7)
        self.assertEqual(hit.info_hash, HASH_A)
        self.assertTrue(hit.magnet.startswith("magnet:?xt=urn:btih:" + HASH_A))

    def test_garbage_numbers_rejected(self):
        row = _row("Some Game")
        row["size"] = "big"
        self.assertIsNone(game_torrents._normalize_hit(row))


class TestMagnetAndSize(unittest.TestCase):
    def test_magnet_encodes_name(self):
        magnet = build_magnet(HASH_B, "Some Game: v1.2 (GOTY)")
        self.assertIn("xt=urn:btih:" + HASH_B, magnet)
        # Fully percent-encoded (safe=''), so parens/colons can't break
        # Discord markdown links.
        self.assertIn("dn=Some%20Game%3A%20v1.2%20%28GOTY%29", magnet)

    def test_magnet_has_no_trackers(self):
        magnet = build_magnet(HASH_A, "X")
        self.assertNotIn("&tr=", magnet)

    def test_format_size(self):
        self.assertEqual(format_size(10 ** 9), "1.0 GB")
        self.assertEqual(format_size(15 * 10 ** 9), "15.0 GB")
        self.assertEqual(format_size(5 * 10 ** 8), "500.0 MB")
        self.assertEqual(format_size(2 * 10 ** 6), "2.0 MB")
        self.assertEqual(format_size(1500), "1.5 KB")
        self.assertEqual(format_size(999), "999 B")


class TestRankResults(unittest.TestCase):
    def test_seeder_floor_applied(self):
        entries = [
            _row("Dead Game", seeders=4, id="1"),
            _row("Alive Game", seeders=5, info_hash=HASH_B, id="2"),
        ]
        hits = rank_results("game", entries, min_seeders=5)
        self.assertEqual([h.name for h in hits], ["Alive Game"])

    def test_non_game_category_dropped(self):
        entries = [_row("Inception Movie", category="201", id="1")]
        self.assertEqual(rank_results("inception", entries), [])

    def test_games_subcategories_kept(self):
        for cat in ("400", "401", "402", "403", "404", "405", "406"):
            entries = [_row("Some Game", category=cat, id="1")]
            hits = rank_results("some game", entries)
            self.assertEqual(len(hits), 1, f"cat {cat} dropped")

    def test_duplicate_hash_deduped_keeping_healthy_copy(self):
        entries = [
            _row("Same Game", seeders=10, info_hash=HASH_A, id="1"),
            _row("Same Game", seeders=90, info_hash=HASH_A, id="2"),
        ]
        hits = rank_results("same game", entries)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].seeders, 90)

    def test_real_game_outranks_keyword_junk(self):
        # The junk row has more seeders but only overlaps one query token.
        entries = [
            _row("Cyberpunk 2077 v2.2 (ALL DLC)", seeders=113, id="1"),
            _row("Probably Stolen - Cyberpunk Shopkeeper Sim", seeders=300,
                 info_hash=HASH_B, id="2"),
        ]
        hits = rank_results("cyberpunk 2077", entries)
        self.assertEqual(hits[0].name, "Cyberpunk 2077 v2.2 (ALL DLC)")

    def test_update_penalized_when_not_asked(self):
        entries = [
            _row("Elden Ring v1.16 Full Game", seeders=50, id="1"),
            _row("Elden Ring - Update Only v1.03", seeders=60,
                 info_hash=HASH_B, id="2"),
        ]
        hits = rank_results("elden ring", entries)
        self.assertEqual(hits[0].name, "Elden Ring v1.16 Full Game")

    def test_mirror_only_when_relevant(self):
        # Second hit shares one token -> below the mirror floor -> dropped.
        entries = [
            _row("Hollow Knight", seeders=100, id="1"),
            _row("Knight's Folly (not the game)", seeders=400,
                 info_hash=HASH_B, id="2"),
        ]
        hits = rank_results("hollow knight", entries)
        self.assertEqual(len(hits), 1)

    def test_second_relevant_hit_offered_as_mirror(self):
        entries = [
            _row("Hollow Knight v1.5", seeders=88, id="1"),
            _row("Hollow Knight Silksong", seeders=128, info_hash=HASH_B, id="2"),
        ]
        hits = rank_results("hollow knight", entries)
        self.assertEqual(len(hits), 2)
        self.assertEqual({h.name for h in hits},
                         {"Hollow Knight v1.5", "Hollow Knight Silksong"})

    def test_max_two_results(self):
        entries = [
            _row("Hollow Knight One", seeders=200, id="1"),
            _row("Hollow Knight Two", seeders=150, info_hash=HASH_B, id="2"),
            _row("Hollow Knight Three", seeders=100,
                 info_hash="A" * 40, id="3"),
        ]
        hits = rank_results("hollow knight", entries)
        self.assertEqual(len(hits), 2)

    def test_empty_and_none_inputs(self):
        self.assertEqual(rank_results("x", []), [])
        self.assertEqual(rank_results("x", None), [])


class TestFetchTorrents(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.responses = {}  # cat -> rows; missing cat means unfiltered call

        async def fake_get(query, cat=None):
            self.calls.append((query, cat))
            return self.responses.get(cat, [])

        async def fake_repack_search(base, query):
            return []

        async def fake_repack_get(url):
            return ""

        self._orig = game_torrents._apibay_get
        self._orig_rs = game_torrents._repack_search
        self._orig_rg = game_torrents._repack_get
        game_torrents._apibay_get = fake_get
        game_torrents._repack_search = fake_repack_search
        game_torrents._repack_get = fake_repack_get
        game_torrents._cache.clear()

    def tearDown(self):
        game_torrents._apibay_get = self._orig
        game_torrents._repack_search = self._orig_rs
        game_torrents._repack_get = self._orig_rg
        game_torrents._cache.clear()

    def test_empty_query_rejected(self):
        with self.assertRaises(TorrentError):
            _run(fetch_torrents("   "))
        self.assertEqual(self.calls, [])

    def test_queries_category_first(self):
        self.responses[400] = [_row("Hollow Knight", id="1")]
        hits = _run(fetch_torrents("hollow knight", now=1000.0))
        self.assertEqual(len(hits), 1)
        self.assertEqual(self.calls[0], ("hollow knight", 400))

    def test_falls_back_to_unfiltered_when_category_empty(self):
        self.responses[400] = []
        self.responses[None] = [_row("Hollow Knight", id="1")]
        hits = _run(fetch_torrents("hollow knight", now=1000.0))
        self.assertEqual(len(hits), 1)
        self.assertEqual(self.calls, [("hollow knight", 400),
                                      ("hollow knight", None)])

    def test_no_safe_matches_raises(self):
        self.responses[400] = [_row("Hollow Knight", seeders=2, id="1")]
        self.responses[None] = [_row("Hollow Knight", seeders=2, id="1")]
        with self.assertRaises(TorrentError) as ctx:
            _run(fetch_torrents("hollow knight", now=1000.0))
        self.assertIn("hollow knight", str(ctx.exception))

    def test_results_cached_within_ttl(self):
        self.responses[400] = [_row("Hollow Knight", id="1")]
        first = _run(fetch_torrents("hollow knight", now=1000.0))
        second = _run(fetch_torrents("hollow knight", now=1200.0))
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertEqual(len(self.calls), 1)  # second call served from cache

    def test_cache_expires(self):
        self.responses[400] = [_row("Hollow Knight", id="1")]
        _run(fetch_torrents("hollow knight", now=1000.0))
        _run(fetch_torrents("hollow knight", now=1000.0 + game_torrents._CACHE_TTL + 1))
        self.assertEqual(len(self.calls), 2)

    def test_long_query_truncated(self):
        self.responses[400] = [_row("X", id="1")]
        _run(fetch_torrents("y" * 250, now=1000.0))
        self.assertEqual(len(self.calls[0][0]), 100)


class TestBuildResultEmbed(unittest.TestCase):
    def test_embed_shows_magnet_and_facts(self):
        hit = game_torrents._normalize_hit(
            _row("Hollow Knight", seeders=88, leechers=9, size=1625695691))
        embed = build_result_embed(hit)
        self.assertEqual(embed.title, "Hollow Knight")
        self.assertIn("magnet:?xt=urn:btih:" + HASH_A, embed.description)
        fields = {f.name: f.value for f in embed.fields}
        self.assertEqual(fields["Size"], "1.6 GB")
        self.assertEqual(fields["Health"], "\u2b06 88 / \u2b07 9")
        self.assertIn("The Pirate Bay", fields["Source"])
        self.assertIn("vip", fields["Source"])

    def test_long_title_truncated(self):
        hit = game_torrents._normalize_hit(_row("X" * 400))
        embed = build_result_embed(hit)
        self.assertLessEqual(len(embed.title), 256)


class TestRepackHelpers(unittest.TestCase):
    def test_extract_magnet_hash(self):
        html = ('<a href="magnet:?xt=urn:btih:7CF4D7D93EF9BBB858F8B0FA78E4'
                'CDCD4EC89A09&amp;dn=x">magnet</a>')
        self.assertEqual(
            game_torrents._extract_magnet_hash(html),
            "7CF4D7D93EF9BBB858F8B0FA78E4CDCD4EC89A09")

    def test_extract_magnet_hash_rejects_zero_and_missing(self):
        self.assertIsNone(game_torrents._extract_magnet_hash("no magnet"))
        self.assertIsNone(game_torrents._extract_magnet_hash(
            "magnet:?xt=urn:btih:" + "0" * 40))

    def test_extract_size_bytes(self):
        self.assertEqual(
            game_torrents._extract_size_bytes("Repack Size: 4.1 GB"),
            int(4.1 * 10 ** 9))
        self.assertEqual(
            game_torrents._extract_size_bytes('Size: <strong>12 MB'),
            12 * 10 ** 6)
        self.assertIsNone(game_torrents._extract_size_bytes("no size here"))


class TestRepackFallback(unittest.TestCase):
    """apibay unreachable -> repack sites take over; all down -> friendly
    error; reachable-but-empty -> 'no safe matches'."""

    def setUp(self):
        self.repack_calls = []

        async def failing_apibay(query, cat=None):
            raise TorrentError("Couldn't reach The Pirate Bay right now.")

        async def fake_repack_search(base, query):
            self.repack_calls.append(base)
            return self.search_results.get(base, [])

        async def fake_repack_get(url):
            return POST_HTML

        self._orig = (game_torrents._apibay_get, game_torrents._repack_search,
                      game_torrents._repack_get)
        game_torrents._apibay_get = failing_apibay
        game_torrents._repack_search = fake_repack_search
        game_torrents._repack_get = fake_repack_get
        game_torrents._cache.clear()
        self.search_results = {
            "https://fitgirl-repacks.site": [
                {"title": "Hollow Knight &#8211; v1.5", "url": "https://fit/"},
            ],
            "https://dodi-repacks.site": [],
        }

    def tearDown(self):
        (game_torrents._apibay_get, game_torrents._repack_search,
         game_torrents._repack_get) = self._orig
        game_torrents._cache.clear()

    def test_falls_back_to_repack_sites_when_apibay_down(self):
        hits = _run(fetch_torrents("hollow knight", now=1000.0))
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(hit.site, "FitGirl")
        self.assertIsNone(hit.seeders)
        self.assertTrue(hit.magnet.startswith("magnet:?xt=urn:btih:"))
        self.assertEqual(hit.size, int(4.1 * 10 ** 9))
        self.assertEqual(len(self.repack_calls), 2)  # both sites searched

    def test_all_sources_down_raises_unreachable_error(self):
        async def failing_search(base, query):
            raise TorrentError("down")

        game_torrents._repack_search = failing_search
        with self.assertRaises(TorrentError) as ctx:
            _run(fetch_torrents("hollow knight", now=1000.0))
        self.assertIn("Couldn't reach any torrent source", str(ctx.exception))

    def test_reachable_but_empty_raises_no_matches(self):
        self.search_results = {"https://fitgirl-repacks.site": [],
                               "https://dodi-repacks.site": []}
        with self.assertRaises(TorrentError) as ctx:
            _run(fetch_torrents("hollow knight", now=1000.0))
        self.assertIn("No safe matches", str(ctx.exception))

    def test_repack_embed_shows_site_and_health(self):
        hit = TorrentHit(
            name="Hollow Knight", size=int(4.1 * 10 ** 9), seeders=None,
            leechers=None, info_hash=HASH_A, magnet=build_magnet(HASH_A, "X"),
            status="", category=0, added=0, site="FitGirl",
            url="https://fitgirl-repacks.site/hollow-knight/")
        embed = build_result_embed(hit)
        fields = {f.name: f.value for f in embed.fields}
        self.assertEqual(fields["Health"], "n/a (repack site)")
        self.assertEqual(fields["Source"],
                         "[FitGirl](https://fitgirl-repacks.site/hollow-knight/)")


POST_HTML = ('<p>Repack Size: 4.1 GB</p>'
             '<a href="magnet:?xt=urn:btih:7CF4D7D93EF9BBB858F8B0FA78E4'
             'CDCD4EC89A09&amp;dn=hollow">magnet</a>')

class TestTorrentCacheFixes(unittest.TestCase):
    """Failed lookups must not be cached; the cache must stay bounded."""

    def _snapshot_cache(self):
        cache = game_torrents._cache
        return dict(cache)

    def _restore_all(self, saved_fns, saved_cache):
        game_torrents._apibay_get, game_torrents._repack_search, game_torrents._repack_get = saved_fns
        cache = game_torrents._cache
        cache.clear()
        cache.update(saved_cache)

    def test_all_sources_down_not_cached(self):
        saved_fns = (
            game_torrents._apibay_get,
            game_torrents._repack_search,
            game_torrents._repack_get,
        )
        saved_cache = self._snapshot_cache()
        game_torrents._cache.clear()

        async def dead_apibay(*args, **kwargs):
            raise TorrentError("down")

        async def dead_repack_search(*args, **kwargs):
            raise TorrentError("down")

        try:
            game_torrents._apibay_get = dead_apibay
            game_torrents._repack_search = dead_repack_search
            with self.assertRaises(TorrentError):
                _run(fetch_torrents("outage game", now=1000.0))
            self.assertNotIn("outage game", game_torrents._cache)
        finally:
            self._restore_all(saved_fns, saved_cache)

    def test_cache_caps_at_256_evicting_oldest_expiry(self):
        saved_fns = (
            game_torrents._apibay_get,
            game_torrents._repack_search,
            game_torrents._repack_get,
        )
        saved_cache = self._snapshot_cache()
        game_torrents._cache.clear()
        game_torrents._cache["oldest"] = (1100.0, [])
        for i in range(255):
            game_torrents._cache["k{}".format(i)] = (1200.0 + i, [])

        async def fake_apibay(*args, **kwargs):
            return [_row("New Game", info_hash=HASH_A)]

        async def fake_repack_search(*args, **kwargs):
            return []

        try:
            game_torrents._apibay_get = fake_apibay
            game_torrents._repack_search = fake_repack_search
            _run(fetch_torrents("new game", now=1000.0))
            self.assertEqual(len(game_torrents._cache), 256)
            self.assertNotIn("oldest", game_torrents._cache)
            self.assertIn("new game", game_torrents._cache)
        finally:
            self._restore_all(saved_fns, saved_cache)


if __name__ == "__main__":
    unittest.main()