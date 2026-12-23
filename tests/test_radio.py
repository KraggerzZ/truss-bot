"""Unit tests for Radio Browser parsing, deduplication, and station ranking."""

import unittest

from radio import (
    RadioStation,
    normalize_country_filter,
    parse_radio_stations,
    rank_radio_stations,
)


class TestCountryFilter(unittest.TestCase):
    def test_country_codes_aliases_and_names(self):
        self.assertEqual(normalize_country_filter("UK"), ("GB", None))
        self.assertEqual(normalize_country_filter("uk"), ("GB", None))
        self.assertEqual(normalize_country_filter("us"), ("US", None))
        self.assertEqual(normalize_country_filter("DE"), ("DE", None))
        self.assertEqual(normalize_country_filter("Germany"), (None, "Germany"))
        self.assertEqual(normalize_country_filter("  "), (None, None))
        self.assertEqual(normalize_country_filter(None), (None, None))


class TestParseRadioStations(unittest.TestCase):
    def test_filters_broken_and_invalid_entries(self):
        raw = [
            {
                "stationuuid": "broken",
                "name": "Broken Station",
                "url_resolved": "https://example.com/stream.mp3",
                "lastcheckok": 0,
            },
            {
                "stationuuid": "ftp",
                "name": "Non-HTTP Station",
                "url_resolved": "ftp://example.com/stream.mp3",
                "lastcheckok": 1,
            },
            {
                "stationuuid": "empty-name",
                "name": "   ",
                "url_resolved": "https://example.com/stream2.mp3",
                "lastcheckok": 1,
            },
            {
                "stationuuid": "bad-url-space",
                "name": "Bad Space URL",
                "url_resolved": "https://example.com/my stream.mp3",
                "lastcheckok": 1,
            },
            {
                "stationuuid": "good",
                "name": "  BBC   Radio 1  ",
                "url_resolved": "https://example.com/bbc1.m3u8",
                "homepage": "not-a-url",
                "favicon": "https://example.com/logo.png",
                "country": "United Kingdom",
                "countrycode": "gb",
                "tags": "pop, dance, Pop, , top 40, uk",
                "codec": "UNKNOWN",
                "bitrate": 128,
                "hls": 1,
                "clickcount": 50,
                "votes": 5,
                "lastcheckok": 1,
            },
        ]
        stations = parse_radio_stations(raw)
        self.assertEqual(len(stations), 1)
        st = stations[0]
        self.assertEqual(st.name, "BBC Radio 1")
        self.assertIsNone(st.homepage)
        self.assertEqual(st.favicon, "https://example.com/logo.png")
        self.assertEqual(st.country_code, "GB")
        self.assertEqual(st.codec, "")
        self.assertEqual(st.tags, ["pop", "dance", "top 40", "uk"])
        self.assertTrue(st.hls)
        self.assertEqual(st.subtitle, "GB \u00b7 128 kbps \u00b7 pop, dance, top 40")

    def test_deduplicates_by_stream_url_and_name_country_keeping_best(self):
        raw = [
            {
                "stationuuid": "1",
                "name": "Chill Radio",
                "url_resolved": "https://example.com/chill",
                "countrycode": "US",
                "codec": "MP3",
                "bitrate": 64,
                "clickcount": 10,
                "lastcheckok": 1,
            },
            {
                "stationuuid": "2",
                "name": "Chill Radio",
                "url_resolved": "https://example.com/CHILL",
                "countrycode": "US",
                "codec": "MP3",
                "bitrate": 192,
                "clickcount": 200,
                "lastcheckok": 1,
            },
            {
                "stationuuid": "3",
                "name": "Chill   Radio!",
                "url_resolved": "https://example.com/chill-alt",
                "countrycode": "US",
                "codec": "AAC",
                "bitrate": 128,
                "clickcount": 50,
                "lastcheckok": 1,
            },
        ]
        stations = parse_radio_stations(raw)
        self.assertEqual(len(stations), 1)
        self.assertEqual(stations[0].station_uuid, "2")
        self.assertEqual(stations[0].clickcount, 200)

    def test_subtitle_truncated_to_100_chars(self):
        st = RadioStation(
            station_uuid="x",
            name="Long Tags FM",
            stream_url="https://example.com/long",
            country="A Very Long Country Name Indeed",
            codec="AAC+",
            bitrate=320,
            tags=["extremely-long-tag-one-" * 3, "extremely-long-tag-two-" * 3],
        )
        self.assertLessEqual(len(st.subtitle), 100)


class TestRankRadioStations(unittest.TestCase):
    def test_exact_name_match_beats_longer_variants(self):
        stations = [
            RadioStation(
                station_uuid="anthems",
                name="BBC Radio 1 Anthems: All-day anthems from the 00s to now and lots of extra keywords here",
                stream_url="https://example.com/anthems",
                country_code="GB",
                codec="AAC+",
                bitrate=128,
                clickcount=500,
                votes=20,
            ),
            RadioStation(
                station_uuid="exact",
                name="BBC Radio 1",
                stream_url="https://example.com/bbc1",
                country_code="GB",
                codec="AAC+",
                bitrate=101,
                clickcount=100,
                votes=1,
            ),
        ]
        ranked = rank_radio_stations(stations, "BBC Radio 1")
        self.assertEqual(ranked[0].station_uuid, "exact")

    def test_genre_tag_search_prefers_matching_popular_station(self):
        stations = [
            RadioStation(
                station_uuid="unrelated",
                name="News Talk AM",
                stream_url="https://example.com/news",
                tags=["news", "talk"],
                codec="MP3",
                bitrate=128,
                clickcount=1000,
            ),
            RadioStation(
                station_uuid="lofi_top",
                name="Lofi 24/7",
                stream_url="https://example.com/lofi",
                tags=["lofi", "chill", "study"],
                codec="MP3",
                bitrate=192,
                clickcount=250,
            ),
        ]
        ranked = rank_radio_stations(stations, "lofi")
        self.assertEqual(ranked[0].station_uuid, "lofi_top")


if __name__ == "__main__":
    unittest.main()
