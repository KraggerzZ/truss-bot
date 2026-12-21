"""Unit tests for Spotify metadata parsing and YouTube candidate matching."""

import json
import unittest

from spotify import (
    SpotifyError,
    SpotifyTrackMeta,
    build_youtube_search_queries,
    is_spotify_input,
    is_url,
    parse_spotify_embed_html,
    parse_spotify_input,
    parse_spotify_og_html,
    pick_best_text_search_match,
    pick_best_youtube_match,
    score_text_search_candidate,
    score_youtube_candidate,
)


def _make_embed_html(page_props: dict) -> str:
    payload = {"props": {"pageProps": page_props}}
    return (
        "<html><head></head><body>"
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'
        "</body></html>"
    )


class TestSpotifyInputParsing(unittest.TestCase):
    def test_detects_and_parses_urls_and_uris(self):
        cases = [
            ("https://open.spotify.com/track/4PTG3Z6ehGkBFwjybzWkR8?si=abc", ("track", "4PTG3Z6ehGkBFwjybzWkR8")),
            ("open.spotify.com/intl-en/track/4PTG3Z6ehGkBFwjybzWkR8", ("track", "4PTG3Z6ehGkBFwjybzWkR8")),
            ("https://open.spotify.com/intl-pt-br/album/5Z9iiGl2FcIfa3BMiv6OIw", ("album", "5Z9iiGl2FcIfa3BMiv6OIw")),
            ("https://play.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", ("playlist", "37i9dQZF1DXcBWIGoYBM5M")),
            ("https://open.spotify.com/embed/track/4PTG3Z6ehGkBFwjybzWkR8", ("track", "4PTG3Z6ehGkBFwjybzWkR8")),
            ("spotify:track:4PTG3Z6ehGkBFwjybzWkR8", ("track", "4PTG3Z6ehGkBFwjybzWkR8")),
            ("spotify:album:5Z9iiGl2FcIfa3BMiv6OIw", ("album", "5Z9iiGl2FcIfa3BMiv6OIw")),
            ("spotify:playlist:37i9dQZF1DXcBWIGoYBM5M", ("playlist", "37i9dQZF1DXcBWIGoYBM5M")),
            ("https://open.spotify.com/artist/0gxyHStUsqpMadRV0Di1Qt", ("artist", "0gxyHStUsqpMadRV0Di1Qt")),
            ("https://open.spotify.com/episode/1234567890abcdef", ("episode", "1234567890abcdef")),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertTrue(is_spotify_input(raw))
                self.assertEqual(parse_spotify_input(raw), expected)

    def test_short_links_detected_as_spotify(self):
        for raw in ("https://spotify.link/abc123", "spoti.fi/xyz987", "https://spotify.app.link/qwe"):
            with self.subTest(raw=raw):
                self.assertTrue(is_spotify_input(raw))
                self.assertIsNone(parse_spotify_input(raw))

    def test_non_spotify_urls_ignored(self):
        for raw in ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "https://youtu.be/dQw4w9WgXcQ", ""):
            with self.subTest(raw=raw):
                self.assertFalse(is_spotify_input(raw))
                self.assertIsNone(parse_spotify_input(raw))


class TestSpotifyEmbedAndOgParsing(unittest.TestCase):
    def test_parse_embed_track(self):
        html_doc = _make_embed_html({
            "state": {
                "data": {
                    "entity": {
                        "name": "Never Gonna Give You Up",
                        "artists": [{"name": "Rick Astley"}],
                        "duration": 213573,
                        "visualIdentity": {
                            "image": [
                                {"url": "https://img/300.jpg", "maxWidth": 300},
                                {"url": "https://img/640.jpg", "maxWidth": 640},
                            ]
                        },
                    }
                }
            }
        })
        tracks, collection_name, truncated = parse_spotify_embed_html(
            html_doc, "track", "4PTG3Z6ehGkBFwjybzWkR8"
        )
        self.assertIsNone(collection_name)
        self.assertFalse(truncated)
        self.assertEqual(len(tracks), 1)
        t = tracks[0]
        self.assertEqual(t.title, "Never Gonna Give You Up")
        self.assertEqual(t.artists, ["Rick Astley"])
        self.assertEqual(t.duration_sec, 214)
        self.assertEqual(t.thumbnail, "https://img/640.jpg")
        self.assertEqual(t.display_title, "Rick Astley - Never Gonna Give You Up")

    def test_parse_embed_album_and_playlist_with_nbsp_and_truncation(self):
        html_doc = _make_embed_html({
            "state": {
                "data": {
                    "entity": {
                        "name": "Test Playlist",
                        "coverArt": {"sources": [{"url": "https://img/playlist.jpg"}]},
                        "trackList": [
                            {
                                "title": "Song One",
                                "subtitle": "Artist A,\u00a0Artist B",
                                "duration": 180400,
                                "uri": "spotify:track:111AAA",
                                "entityType": "track",
                            },
                            {
                                "title": "Podcast Episode",
                                "subtitle": "Some Show",
                                "duration": 900000,
                                "uri": "spotify:episode:222BBB",
                                "entityType": "episode",
                            },
                            {
                                "title": "Song Two",
                                "subtitle": "Artist C",
                                "duration": 200000,
                                "uri": "spotify:track:333CCC",
                                "entityType": "track",
                            },
                            {
                                "title": "Song Three",
                                "subtitle": "Artist D",
                                "duration": 210000,
                                "uri": "spotify:track:444DDD",
                                "entityType": "track",
                            },
                        ],
                    }
                }
            }
        })
        tracks, collection_name, truncated = parse_spotify_embed_html(
            html_doc, "playlist", "37i9dQZF1DXcBWIGoYBM5M", max_items=2
        )
        self.assertEqual(collection_name, "Test Playlist")
        self.assertTrue(truncated)
        self.assertEqual(len(tracks), 2)
        self.assertEqual(tracks[0].artists, ["Artist A", "Artist B"])
        self.assertEqual(tracks[0].spotify_url, "https://open.spotify.com/track/111AAA")
        self.assertEqual(tracks[0].thumbnail, "https://img/playlist.jpg")
        self.assertEqual(tracks[1].title, "Song Two")

    def test_parse_embed_404_raises(self):
        html_doc = _make_embed_html({"status": 404, "title": "Page not found"})
        with self.assertRaises(SpotifyError):
            parse_spotify_embed_html(html_doc, "track", "000000")

    def test_parse_og_html_unescapes_entities(self):
        html_doc = """
        <html><head>
          <meta property="og:title" content="Rock &amp; Roll" />
          <meta property="music:musician_description" content="Artist One" />
          <meta property="music:musician_description" content="Artist O&#x27;Two" />
          <meta property="music:duration" content="245" />
          <meta property="og:image" content="https://i.scdn.co/image/cover.jpg" />
        </head></html>
        """
        meta = parse_spotify_og_html(html_doc, "abc123")
        self.assertIsNotNone(meta)
        self.assertEqual(meta.title, "Rock & Roll")
        self.assertEqual(meta.artists, ["Artist One", "Artist O'Two"])
        self.assertEqual(meta.duration_sec, 245)
        self.assertEqual(meta.thumbnail, "https://i.scdn.co/image/cover.jpg")


class TestYouTubeMatching(unittest.TestCase):
    def test_build_queries_avoids_duplicate_featured_artist(self):
        meta = SpotifyTrackMeta(
            track_id="1",
            title="VOGUE (feat. Tame Impala) - Remastered 2024",
            artists=["Don Toliver", "Tame Impala", "FKA twigs"],
        )
        queries = build_youtube_search_queries(meta)
        self.assertEqual(queries[0], "Don Toliver, FKA twigs - VOGUE (feat. Tame Impala) - Remastered 2024")
        self.assertEqual(queries[1], "Don Toliver VOGUE")

    def test_prefers_topic_official_audio_over_long_video_and_covers(self):
        meta = SpotifyTrackMeta(
            track_id="4PTG3Z6ehGkBFwjybzWkR8",
            title="Never Gonna Give You Up",
            artists=["Rick Astley"],
            duration_sec=214,
        )
        entries = [
            {
                "id": "cover1",
                "title": "Rick Astley - Never Gonna Give You Up (Acoustic Cover)",
                "channel": "Random Guitarist",
                "duration": 215,
            },
            {
                "id": "mv1",
                "title": "Rick Astley - Never Gonna Give You Up (Official Music Video)",
                "channel": "RickAstleyVEVO",
                "duration": 270,
            },
            {
                "id": "topic1",
                "title": "Never Gonna Give You Up",
                "channel": "Rick Astley - Topic",
                "duration": 214,
            },
            {
                "id": "loop1",
                "title": "Rick Astley - Never Gonna Give You Up 1 Hour Loop",
                "channel": "LoopChannel",
                "duration": 3600,
            },
        ]
        best = pick_best_youtube_match(entries, meta)
        self.assertIsNotNone(best)
        self.assertEqual(best["id"], "topic1")

    def test_rejects_wrong_artist_with_same_title(self):
        meta = SpotifyTrackMeta(
            track_id="2",
            title="Hello",
            artists=["Adele"],
            duration_sec=295,
        )
        wrong_artist = {
            "id": "lionel",
            "title": "Lionel Richie - Hello (Official Video)",
            "channel": "Lionel Richie",
            "duration": 250,
        }
        right_artist = {
            "id": "adele",
            "title": "Adele - Hello (Official Music Video)",
            "channel": "AdeleVEVO",
            "duration": 295,
        }
        best = pick_best_youtube_match([wrong_artist, right_artist], meta)
        self.assertEqual(best["id"], "adele")

    def test_allows_remix_when_spotify_track_is_a_remix(self):
        meta = SpotifyTrackMeta(
            track_id="3",
            title="Summertime Sadness (Cedric Gervais Remix)",
            artists=["Lana Del Rey", "Cedric Gervais"],
            duration_sec=215,
        )
        remix_entry = {
            "id": "remix_ok",
            "title": "Lana Del Rey - Summertime Sadness (Cedric Gervais Remix)",
            "channel": "LanaDelReyVEVO",
            "duration": 215,
        }
        nightcore_entry = {
            "id": "nightcore_bad",
            "title": "Lana Del Rey - Summertime Sadness (Nightcore Remix)",
            "channel": "NightcoreFan",
            "duration": 170,
        }
        self.assertGreater(
            score_youtube_candidate(remix_entry, meta),
            score_youtube_candidate(nightcore_entry, meta),
        )

    def test_artist_name_containing_variant_word_not_penalized(self):
        meta = SpotifyTrackMeta(
            track_id="4",
            title="Rather Be",
            artists=["Clean Bandit"],
            duration_sec=227,
        )
        clean_entry = {
            "id": "cb1",
            "title": "Clean Bandit - Rather Be",
            "channel": "Clean Bandit - Topic",
            "duration": 227,
        }
        live_entry = {
            "id": "cb_live",
            "title": "Clean Bandit - Rather Be (Live Acoustic)",
            "channel": "Festival Stage",
            "duration": 240,
        }
        self.assertGreater(
            score_youtube_candidate(clean_entry, meta),
            score_youtube_candidate(live_entry, meta),
        )

    def test_handles_accents_shorts_and_livestreams(self):
        meta = SpotifyTrackMeta(
            track_id="5",
            title="Halo",
            artists=["Beyoncé"],
            duration_sec=261,
        )
        entries = [
            {
                "id": "short1",
                "title": "Beyonce Halo #shorts",
                "channel": "Clips",
                "duration": 15,
            },
            {
                "id": "live1",
                "title": "Beyonce - Halo 24/7 Stream",
                "channel": "Radio",
                "duration": None,
                "is_live": True,
            },
            {
                "id": "good1",
                "title": "Beyonce - Halo (Official Audio)",
                "channel": "Beyonce - Topic",
                "duration": 261,
            },
        ]
        best = pick_best_youtube_match(entries, meta)
        self.assertEqual(best["id"], "good1")


class TestUrlAndTextSearch(unittest.TestCase):
    def test_is_url_distinguishes_queries_from_links(self):
        urls = [
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "http://youtu.be/dQw4w9WgXcQ",
            "youtu.be/dQw4w9WgXcQ",
            "youtube.com/playlist?list=PL123",
            "www.soundcloud.com/artist/track",
            "music.youtube.com/watch?v=abc123",
            "example.com/audio/song.mp3",
        ]
        queries = [
            "",
            "drake headlines",
            "Mr.Brightside",
            "B.Y.O.B.",
            "AC/DC",
            "rick astley never gonna give you up",
            "check https://example.com later",
        ]
        for u in urls:
            with self.subTest(url=u):
                self.assertTrue(is_url(u))
        for q in queries:
            with self.subTest(query=q):
                self.assertFalse(is_url(q))

    def test_text_search_picks_official_upload_for_drake_headlines(self):
        entries = [
            {
                "id": "slowed1",
                "title": "Drake - Headlines (Slowed + Reverb)",
                "channel": "Mood Edits",
                "duration": 265,
            },
            {
                "id": "react1",
                "title": "First Time Hearing Drake - Headlines Reaction",
                "channel": "ReactGuy",
                "duration": 540,
            },
            {
                "id": "short1",
                "title": "Drake Headlines #shorts",
                "channel": "RapClips",
                "duration": 18,
            },
            {
                "id": "live1",
                "title": "Drake Headlines 24/7 Live Radio",
                "channel": "HipHopRadio",
                "duration": None,
                "is_live": True,
            },
            {
                "id": "official1",
                "title": "Drake - Headlines (Official Video)",
                "channel": "DrakeVEVO",
                "duration": 245,
            },
        ]
        best = pick_best_text_search_match(entries, "drake headlines")
        self.assertIsNotNone(best)
        self.assertEqual(best["id"], "official1")

    def test_text_search_matches_artist_from_topic_channel(self):
        entries = [
            {
                "id": "cover1",
                "title": "Drake Headlines Guitar Cover",
                "channel": "Guitarist",
                "duration": 230,
            },
            {
                "id": "topic1",
                "title": "Headlines",
                "channel": "Drake - Topic",
                "duration": 236,
            },
        ]
        best = pick_best_text_search_match(entries, "drake headlines")
        self.assertIsNotNone(best)
        self.assertEqual(best["id"], "topic1")

    def test_text_search_respects_explicit_variant_request(self):
        standard = {
            "id": "std1",
            "title": "Drake - Headlines (Official Audio)",
            "channel": "Drake - Topic",
            "duration": 236,
        }
        instrumental = {
            "id": "inst1",
            "title": "Drake - Headlines (Instrumental)",
            "channel": "BeatsChannel",
            "duration": 236,
        }
        slowed = {
            "id": "slow1",
            "title": "Drake - Headlines (Slowed)",
            "channel": "SlowedEdits",
            "duration": 265,
        }
        self.assertEqual(
            pick_best_text_search_match([standard, instrumental], "drake headlines instrumental")["id"],
            "inst1",
        )
        self.assertEqual(
            pick_best_text_search_match([standard, slowed], "drake headlines slowed")["id"],
            "slow1",
        )

    def test_text_search_penalizes_long_mix_unless_requested(self):
        normal_song = {
            "id": "song1",
            "title": "Drake - Headlines",
            "channel": "Drake - Topic",
            "duration": 236,
        }
        hour_mix = {
            "id": "mix1",
            "title": "Drake - Headlines 1 Hour Mix",
            "channel": "MixChannel",
            "duration": 3600,
        }
        self.assertGreater(
            score_text_search_candidate(normal_song, "drake headlines"),
            score_text_search_candidate(hour_mix, "drake headlines"),
        )
        self.assertGreater(
            score_text_search_candidate(hour_mix, "drake headlines 1 hour mix"),
            score_text_search_candidate(normal_song, "drake headlines 1 hour mix"),
        )


if __name__ == "__main__":
    unittest.main()
