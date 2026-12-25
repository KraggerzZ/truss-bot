"""Live internet radio station search and ranking via the Radio Browser API.

Uses the free, public Radio Browser directory (api.radio-browser.info) -- no
API keys or credentials required.
"""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from dataclasses import dataclass, field

log = logging.getLogger("EpicBot")

RADIO_BROWSER_MIRRORS = (
    "https://de1.api.radio-browser.info",
    "https://fi1.api.radio-browser.info",
    "https://at1.api.radio-browser.info",
)

_COUNTRY_CODE_ALIASES = {
    "UK": "GB",
}


class RadioError(Exception):
    """A user-facing error raised during radio station lookup."""


@dataclass
class RadioStation:
    """Normalized metadata for a playable live internet radio station."""

    station_uuid: str
    name: str
    stream_url: str
    homepage: str | None = None
    favicon: str | None = None
    country: str = ""
    country_code: str = ""
    tags: list[str] = field(default_factory=list)
    codec: str = ""
    bitrate: int = 0
    hls: bool = False
    clickcount: int = 0
    votes: int = 0

    @property
    def subtitle(self) -> str:
        """Compact summary string suitable for Discord embeds and select menus."""
        parts: list[str] = []
        if self.country_code:
            parts.append(self.country_code)
        elif self.country:
            parts.append(self.country[:20])

        codec = self.codec.strip() if self.codec else ""
        if codec.upper() == "UNKNOWN":
            codec = ""
        if codec and self.bitrate > 0:
            parts.append(f"{codec} {self.bitrate} kbps")
        elif self.bitrate > 0:
            parts.append(f"{self.bitrate} kbps")
        elif codec:
            parts.append(codec)

        if self.tags:
            parts.append(", ".join(self.tags[:3]))

        return " \u00b7 ".join(parts)[:100]


def _valid_http_url(url: str | None) -> str | None:
    if not url or not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return None
    if cleaned.lower().startswith(("http://", "https://")):
        return cleaned
    return None


def _safe_nonneg_int(val) -> int:
    try:
        n = int(val)
        return n if n > 0 else 0
    except (TypeError, ValueError):
        return 0


def _normalize_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9]+", " ", stripped.lower())
    return " ".join(cleaned.split())


def _tokenize(text: str) -> set[str]:
    norm = _normalize_text(text)
    if not norm:
        return set()
    return set(norm.split())


def normalize_country_filter(country: str | None) -> tuple[str | None, str | None]:
    """Classify a country filter as (countrycode, country_name)."""
    text = (country or "").strip()
    if not text:
        return None, None
    if len(text) == 2 and text.isascii() and text.isalpha():
        code = text.upper()
        return _COUNTRY_CODE_ALIASES.get(code, code), None
    return None, text


def _parse_tags(raw_tags) -> list[str]:
    if not raw_tags or not isinstance(raw_tags, str):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for part in raw_tags.split(","):
        tag = " ".join(part.strip().split())
        if not tag:
            continue
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(tag)
        if len(out) >= 6:
            break
    return out


def _station_rank_key(st: RadioStation) -> tuple[int, int, int]:
    return (st.clickcount, st.votes, st.bitrate)


def parse_radio_stations(raw_items: list[dict], limit: int = 25) -> list[RadioStation]:
    """Filter, normalize, and deduplicate raw Radio Browser API results."""
    if limit is not None and limit <= 0:
        return []

    by_url: dict[str, RadioStation] = {}
    by_name_country: dict[tuple[str, str], RadioStation] = {}

    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        if item.get("lastcheckok") == 0:
            continue
        stream_url = _valid_http_url(item.get("url_resolved")) or _valid_http_url(item.get("url"))
        if not stream_url:
            continue
        name = " ".join(str(item.get("name") or "").split())
        if not name:
            continue

        raw_codec = str(item.get("codec") or "").strip()
        if raw_codec.upper() == "UNKNOWN":
            raw_codec = ""

        station = RadioStation(
            station_uuid=str(item.get("stationuuid") or ""),
            name=name,
            stream_url=stream_url,
            homepage=_valid_http_url(item.get("homepage")),
            favicon=_valid_http_url(item.get("favicon")),
            country=" ".join(str(item.get("country") or "").split()),
            country_code=str(item.get("countrycode") or "").strip().upper(),
            tags=_parse_tags(item.get("tags")),
            codec=raw_codec,
            bitrate=_safe_nonneg_int(item.get("bitrate")),
            hls=bool(item.get("hls")),
            clickcount=_safe_nonneg_int(item.get("clickcount")),
            votes=_safe_nonneg_int(item.get("votes")),
        )

        url_key = stream_url.lower()
        existing_url = by_url.get(url_key)
        if existing_url is not None and _station_rank_key(existing_url) >= _station_rank_key(station):
            continue

        nc_key = (_normalize_text(name), station.country_code)
        existing_nc = by_name_country.get(nc_key)
        if existing_nc is not None:
            if _station_rank_key(existing_nc) >= _station_rank_key(station):
                continue
            by_url.pop(existing_nc.stream_url.lower(), None)

        if existing_url is not None:
            old_nc_key = (_normalize_text(existing_url.name), existing_url.country_code)
            if by_name_country.get(old_nc_key) is existing_url:
                by_name_country.pop(old_nc_key, None)

        by_url[url_key] = station
        by_name_country[nc_key] = station

    results = list(by_name_country.values())
    return results[:limit] if limit is not None else results


def score_radio_station(station: RadioStation, query: str) -> float:
    """Score a radio station against a user's station name or genre query."""
    q_norm = _normalize_text(query)
    name_norm = _normalize_text(station.name)
    score = 0.0

    if q_norm:
        if name_norm == q_norm:
            score += 120.0
        elif name_norm.startswith(q_norm):
            score += 50.0
        elif q_norm in name_norm:
            score += 25.0

        q_tokens = _tokenize(q_norm)
        if q_tokens:
            name_tokens = _tokenize(name_norm)
            name_recall = len(q_tokens & name_tokens) / len(q_tokens)
            score += 30.0 * name_recall

            tag_tokens = _tokenize(" ".join(station.tags))
            tag_recall = len(q_tokens & tag_tokens) / len(q_tokens)
            score += 15.0 * tag_recall

    # Popularity & stream quality bonuses.
    score += min(30.0, math.log1p(station.clickcount) * 4.0 + math.log1p(station.votes) * 2.0)
    if station.bitrate >= 96:
        score += 6.0
    elif station.bitrate > 0:
        score += 3.0
    if station.codec:
        score += 2.0

    if len(station.name) > 80:
        score -= 5.0

    return score


def rank_radio_stations(
    stations: list[RadioStation],
    query: str,
    limit: int = 10,
) -> list[RadioStation]:
    """Sort stations by relevance score, clickcount, and bitrate."""
    if limit is not None and limit <= 0:
        return []
    ranked = sorted(
        stations,
        key=lambda s: (score_radio_station(s, query), s.clickcount, s.bitrate),
        reverse=True,
    )
    return ranked[:limit] if limit is not None else ranked


async def search_radio_stations(
    query: str,
    user_agent: str,
    country: str | None = None,
    limit: int = 10,
) -> list[RadioStation]:
    """Search the Radio Browser directory across fallback mirrors."""
    import aiohttp

    cleaned = (query or "").strip()
    if not cleaned:
        raise RadioError("Give me a station name or genre to search for.")
    limit = max(1, int(limit))

    country_code, country_name = normalize_country_filter(country)
    base_params = {
        "hidebroken": "true",
        "order": "clickcount",
        "reverse": "true",
    }
    if country_code:
        base_params["countrycode"] = country_code
    elif country_name:
        base_params["country"] = country_name

    headers = {"User-Agent": user_agent or "TrussBot/1.0 (Discord Music Bot)"}
    timeout = aiohttp.ClientTimeout(total=10)
    last_exc: Exception | None = None

    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        for mirror in RADIO_BROWSER_MIRRORS:
            try:
                name_params = {
                    **base_params,
                    "name": cleaned,
                    "limit": str(max(25, limit * 3)),
                }
                async with session.get(f"{mirror}/json/stations/search", params=name_params) as resp:
                    resp.raise_for_status()
                    raw_items = await resp.json()

                if not isinstance(raw_items, list):
                    raw_items = []
                parsed = parse_radio_stations(raw_items, limit=50)

                if len(parsed) < min(limit, 5):
                    tag_params = {
                        **base_params,
                        "tag": cleaned.lower(),
                        "limit": "20",
                    }
                    try:
                        async with session.get(
                            f"{mirror}/json/stations/search", params=tag_params
                        ) as tag_resp:
                            if tag_resp.status < 400:
                                tag_items = await tag_resp.json()
                                if isinstance(tag_items, list):
                                    parsed = parse_radio_stations(
                                        raw_items + tag_items, limit=50
                                    )
                    except Exception as exc:
                        log.debug("Radio tag search fallback failed on %s: %s", mirror, exc)

                return rank_radio_stations(parsed, cleaned, limit=limit)
            except Exception as exc:
                log.warning("Radio Browser mirror %s failed: %s", mirror, exc)
                last_exc = exc

    raise RadioError(
        "Couldn't reach the radio directory right now. Try again in a bit."
    ) from last_exc
