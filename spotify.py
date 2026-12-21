"""Spotify metadata resolution and YouTube candidate matching.

Uses only Spotify's public unauthenticated endpoints (embed pages, OpenGraph
metadata, and oEmbed fallback) -- no API keys or credentials required.
"""

from __future__ import annotations

import html
import json
import re
import unicodedata
from dataclasses import dataclass, field

# Matches open/play.spotify.com URLs (including /embed/ and /intl-xx/ variants).
SPOTIFY_URL_RE = re.compile(
    r"(?:https?://)?(?:open|play)\.spotify\.com/(?:embed/)?(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?"
    r"(track|album|playlist|artist|episode|show)/([A-Za-z0-9]+)",
    re.IGNORECASE,
)

# Matches Spotify desktop/app URIs such as spotify:track:4PTG3Z6ehGkBFwjybzWkR8.
SPOTIFY_URI_RE = re.compile(
    r"^spotify:(track|album|playlist|artist|episode|show):([A-Za-z0-9]+)$",
    re.IGNORECASE,
)

# Matches mobile/share short links that redirect to open.spotify.com.
SPOTIFY_SHORT_RE = re.compile(
    r"^(?:https?://)?(?:spotify\.link|spotify\.app\.link|spoti\.fi)/\S+$",
    re.IGNORECASE,
)

# URL detection patterns for distinguishing links from plain-text song searches.
_HTTP_URL_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)
_KNOWN_MEDIA_HOST_RE = re.compile(
    r"^(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be|soundcloud\.com|vimeo\.com|"
    r"bandcamp\.com|twitch\.tv|dailymotion\.com)(?:/\S*)?$",
    re.IGNORECASE,
)
_DOMAIN_PATH_RE = re.compile(
    r"^(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}(?::\d+)?/\S+$",
    re.IGNORECASE,
)

_SHORT_QUERY_KEYWORDS = ("short", "shorts", "clip", "intro", "skit")
_LONG_QUERY_KEYWORDS = (
    "mix",
    "album",
    "full",
    "hour",
    "hours",
    "live",
    "set",
    "concert",
    "podcast",
    "playlist",
)

_NEXT_DATA_RE = re.compile(
    r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)

_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_META_ATTR_RE = re.compile(r'([a-zA-Z_:.-]+)\s*=\s*(["\'])(.*?)\2', re.DOTALL)

# Phrases that typically indicate a non-original upload on YouTube unless the
# Spotify track itself uses the phrase (e.g. an official Remix or Acoustic).
UNWANTED_VARIANTS = (
    "cover",
    "karaoke",
    "instrumental",
    "nightcore",
    "slowed",
    "reverb",
    "sped up",
    "speed up",
    "8d",
    "remix",
    "acoustic",
    "live",
    "reaction",
    "tutorial",
    "lesson",
    "piano",
    "guitar",
    "bass cover",
    "drum cover",
    "1 hour",
    "10 hours",
    "loop",
    "mashup",
    "parody",
    "chipmunk",
    "ai cover",
    "clean version",
    "tiktok",
    "tik tok",
)

_NOISE_TAGS_RE = re.compile(
    r"\s*[-(\[]\s*(?:feat\.?|ft\.?|with|remaster(?:ed)?(?:\s+\d{4})?|"
    r"\d{4}\s+remaster(?:ed)?|radio\s+edit|single\s+version|album\s+version|"
    r"from\s+[\"'].*?[\"']).*$",
    re.IGNORECASE,
)
_BRACKETS_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")


class SpotifyError(Exception):
    """A user-facing Spotify resolution error."""


@dataclass
class SpotifyTrackMeta:
    """Metadata for a single Spotify track used for YouTube matching and embeds."""

    track_id: str
    title: str
    artists: list[str] = field(default_factory=list)
    duration_sec: int | None = None
    thumbnail: str | None = None
    spotify_url: str = ""

    @property
    def artist_str(self) -> str:
        return ", ".join(self.artists)

    @property
    def display_title(self) -> str:
        if self.artists:
            return f"{self.artist_str} - {self.title}"
        return self.title


def is_url(raw: str) -> bool:
    """Return True if raw looks like a URL rather than a plain-text song search."""
    text = (raw or "").strip()
    if not text or any(ch.isspace() for ch in text):
        return False
    return bool(
        _HTTP_URL_RE.match(text)
        or _KNOWN_MEDIA_HOST_RE.match(text)
        or _DOMAIN_PATH_RE.match(text)
    )


def is_spotify_input(raw: str) -> bool:
    """Return True if the raw input looks like a Spotify URL, URI, or short link."""
    text = (raw or "").strip()
    if not text:
        return False
    if SPOTIFY_URL_RE.search(text) or SPOTIFY_URI_RE.match(text) or SPOTIFY_SHORT_RE.match(text):
        return True
    lower = text.lower()
    return "open.spotify.com" in lower or "play.spotify.com" in lower


def parse_spotify_input(raw: str) -> tuple[str, str] | None:
    """Extract (kind, entity_id) from a Spotify URL or URI, or return None."""
    text = (raw or "").strip()
    if not text:
        return None
    m = SPOTIFY_URI_RE.match(text)
    if m:
        return m.group(1).lower(), m.group(2)
    m = SPOTIFY_URL_RE.search(text)
    if m:
        return m.group(1).lower(), m.group(2)
    return None


def _pick_embed_thumbnail(entity: dict) -> str | None:
    """Choose the largest cover art URL from a Spotify embed entity."""
    images = (entity.get("visualIdentity") or {}).get("image") or []
    valid = [img for img in images if isinstance(img, dict) and img.get("url")]
    if valid:
        valid.sort(key=lambda img: img.get("maxWidth") or 0, reverse=True)
        return valid[0]["url"]
    sources = (entity.get("coverArt") or {}).get("sources") or []
    for src in sources:
        if isinstance(src, dict) and src.get("url"):
            return src["url"]
    return None


def _ms_to_sec(duration_ms) -> int | None:
    if isinstance(duration_ms, (int, float)) and duration_ms > 0:
        return max(1, round(duration_ms / 1000))
    return None


def _track_id_from_uri(uri: str) -> str | None:
    m = SPOTIFY_URI_RE.match((uri or "").strip())
    if m and m.group(1).lower() == "track":
        return m.group(2)
    return None


def parse_spotify_embed_html(
    html_text: str,
    kind: str,
    entity_id: str,
    max_items: int = 100,
) -> tuple[list[SpotifyTrackMeta], str | None, bool]:
    """Parse Spotify's /embed/{kind}/{id} HTML into track metadata.

    Returns (tracks, collection_name, truncated).
    """
    m = _NEXT_DATA_RE.search(html_text or "")
    if not m:
        raise SpotifyError("Couldn't read Spotify's page data.")

    try:
        payload = json.loads(m.group(1))
    except json.JSONDecodeError as exc:
        raise SpotifyError("Couldn't parse Spotify's page data.") from exc

    page_props = (payload.get("props") or {}).get("pageProps") or {}
    entity = ((page_props.get("state") or {}).get("data") or {}).get("entity")
    if page_props.get("status") == 404 or not entity:
        raise SpotifyError(f"That Spotify {kind} doesn't exist or is private.")

    thumb = _pick_embed_thumbnail(entity)

    if kind == "track":
        title = (entity.get("name") or entity.get("title") or "").strip() or "Spotify track"
        artists = [
            a["name"].strip()
            for a in (entity.get("artists") or [])
            if isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"].strip()
        ]
        track = SpotifyTrackMeta(
            track_id=entity_id,
            title=title,
            artists=artists,
            duration_sec=_ms_to_sec(entity.get("duration")),
            thumbnail=thumb,
            spotify_url=f"https://open.spotify.com/track/{entity_id}",
        )
        return [track], None, False

    if kind in ("album", "playlist"):
        collection_name = (entity.get("name") or entity.get("title") or f"Spotify {kind}").strip()
        raw_tracks = entity.get("trackList") or []
        filtered = [
            item
            for item in raw_tracks
            if isinstance(item, dict)
            and (item.get("title") or "").strip()
            and item.get("entityType", "track") == "track"
        ]
        if not filtered:
            raise SpotifyError(f"No playable tracks found in that Spotify {kind}.")

        truncated = len(filtered) > max_items
        tracks: list[SpotifyTrackMeta] = []
        for item in filtered[:max_items]:
            title = item["title"].strip()
            subtitle = (item.get("subtitle") or "").replace("\xa0", " ").strip()
            artists = [a.strip() for a in subtitle.split(",") if a.strip()]
            tid = _track_id_from_uri(item.get("uri") or "")
            spotify_url = (
                f"https://open.spotify.com/track/{tid}"
                if tid
                else f"https://open.spotify.com/{kind}/{entity_id}"
            )
            tracks.append(
                SpotifyTrackMeta(
                    track_id=tid or entity_id,
                    title=title,
                    artists=artists,
                    duration_sec=_ms_to_sec(item.get("duration")),
                    thumbnail=thumb,
                    spotify_url=spotify_url,
                )
            )
        return tracks, collection_name, truncated

    raise SpotifyError(f"Unsupported Spotify type: {kind}")


def parse_spotify_og_html(html_text: str, track_id: str) -> SpotifyTrackMeta | None:
    """Fallback parser using OpenGraph/music meta tags on open.spotify.com/track/{id}."""
    if not html_text:
        return None

    tags: dict[str, list[str]] = {}
    for tag_match in _META_TAG_RE.finditer(html_text):
        attrs: dict[str, str] = {}
        for attr_match in _META_ATTR_RE.finditer(tag_match.group(0)):
            attrs[attr_match.group(1).lower()] = html.unescape(attr_match.group(3))
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        content = attrs.get("content")
        if key and content is not None:
            tags.setdefault(key, []).append(content.strip())

    title = (tags.get("og:title") or [""])[0]
    if not title:
        return None

    artists = [a for a in tags.get("music:musician_description", []) if a]
    if not artists:
        desc = (tags.get("og:description") or [""])[0]
        if " \u00b7 " in desc:
            first_part = desc.split(" \u00b7 ", 1)[0].strip()
            if first_part:
                artists = [a.strip() for a in first_part.split(",") if a.strip()]

    duration_sec = None
    raw_dur = (tags.get("music:duration") or [""])[0]
    if raw_dur.isdigit():
        val = int(raw_dur)
        if val > 0:
            duration_sec = val

    thumb = (tags.get("og:image") or [None])[0]
    return SpotifyTrackMeta(
        track_id=track_id,
        title=title,
        artists=artists,
        duration_sec=duration_sec,
        thumbnail=thumb,
        spotify_url=f"https://open.spotify.com/track/{track_id}",
    )


async def _fetch_text(session, url: str, user_agent: str) -> tuple[int, str, str]:
    async with session.get(url, headers={"User-Agent": user_agent}, allow_redirects=True) as resp:
        text = await resp.text(errors="replace")
        return resp.status, str(resp.url), text


async def resolve_spotify_short_url(url: str, user_agent: str) -> str:
    """Follow a Spotify short link (spotify.link / spoti.fi) to its canonical URL."""
    import aiohttp

    target = url.strip()
    if not target.startswith(("http://", "https://")):
        target = "https://" + target

    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            status, final_url, body = await _fetch_text(session, target, user_agent)
    except Exception as exc:
        raise SpotifyError(f"Couldn't resolve that Spotify short link: {exc}") from exc

    if status >= 400:
        raise SpotifyError("That Spotify short link doesn't exist or expired.")

    if parse_spotify_input(final_url):
        return final_url

    m = SPOTIFY_URL_RE.search(body)
    if m:
        return f"https://open.spotify.com/{m.group(1).lower()}/{m.group(2)}"

    raise SpotifyError("Couldn't resolve that Spotify short link.")


async def fetch_spotify_metadata(
    raw_url: str,
    user_agent: str,
    max_items: int = 100,
) -> tuple[str, list[SpotifyTrackMeta], str | None, bool]:
    """Resolve a Spotify track, album, playlist, URI, or short link into track metadata.

    Returns (kind, tracks, collection_name, truncated).
    """
    import aiohttp

    url = (raw_url or "").strip()
    if SPOTIFY_SHORT_RE.match(url):
        url = await resolve_spotify_short_url(url, user_agent)

    parsed = parse_spotify_input(url)
    if not parsed:
        raise SpotifyError(
            "Couldn't recognize that Spotify link — paste a track, album, or playlist link."
        )

    kind, entity_id = parsed
    if kind not in ("track", "album", "playlist"):
        raise SpotifyError(
            f"Spotify {kind} links aren't supported — paste a track, album, or playlist link."
        )

    timeout = aiohttp.ClientTimeout(total=15)
    embed_url = f"https://open.spotify.com/embed/{kind}/{entity_id}"
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            status, _, embed_html = await _fetch_text(session, embed_url, user_agent)
            if status == 404:
                raise SpotifyError(f"That Spotify {kind} doesn't exist or is private.")
            if status >= 400:
                raise SpotifyError(f"Spotify returned HTTP {status} for that {kind}.")
            tracks, collection_name, truncated = parse_spotify_embed_html(
                embed_html, kind, entity_id, max_items=max_items
            )
            return kind, tracks, collection_name, truncated
        except SpotifyError as exc:
            # 404 / private / unsupported errors are authoritative; don't hide them.
            if kind != "track" or "doesn't exist or is private" in str(exc):
                raise
        except Exception as exc:
            if kind != "track":
                raise SpotifyError(f"Couldn't fetch Spotify {kind} info: {exc}") from exc

        # Track fallbacks: OpenGraph HTML on open.spotify.com, then oEmbed.
        try:
            status, _, page_html = await _fetch_text(
                session, f"https://open.spotify.com/track/{entity_id}", user_agent
            )
            if status == 404:
                raise SpotifyError("That Spotify track doesn't exist or is private.")
            if status < 400:
                meta = parse_spotify_og_html(page_html, entity_id)
                if meta:
                    return "track", [meta], None, False
        except SpotifyError:
            raise
        except Exception:
            pass

        try:
            oembed_url = (
                f"https://open.spotify.com/oembed?url=https://open.spotify.com/track/{entity_id}"
            )
            async with session.get(oembed_url, headers={"User-Agent": user_agent}) as resp:
                if resp.status == 404:
                    raise SpotifyError("That Spotify track doesn't exist or is private.")
                resp.raise_for_status()
                data = await resp.json()
                meta = SpotifyTrackMeta(
                    track_id=entity_id,
                    title=(data.get("title") or "").strip() or "Spotify track",
                    thumbnail=data.get("thumbnail_url"),
                    spotify_url=f"https://open.spotify.com/track/{entity_id}",
                )
                return "track", [meta], None, False
        except SpotifyError:
            raise
        except Exception as exc:
            raise SpotifyError(f"Couldn't fetch that Spotify track: {exc}") from exc


# ---------------------------------------------------------------------------
# YouTube query construction and candidate scoring
# ---------------------------------------------------------------------------
def _normalize_text(text: str) -> str:
    """Fold accents, lowercase, and collapse punctuation into spaces."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9]+", " ", stripped.lower())
    return " ".join(cleaned.split())


def _strip_parentheticals(title: str) -> str:
    """Remove bracketed extras and trailing edition tags for core title matching."""
    no_brackets = _BRACKETS_RE.sub(" ", title or "")
    no_tags = _NOISE_TAGS_RE.sub("", no_brackets)
    return " ".join(no_tags.split()).strip()


def _tokenize(text: str) -> set[str]:
    norm = _normalize_text(text)
    if not norm:
        return set()
    tokens = norm.split()
    multi = {t for t in tokens if len(t) > 1}
    return multi or set(tokens)


def build_youtube_search_queries(meta: SpotifyTrackMeta) -> list[str]:
    """Build ordered YouTube search queries for a Spotify track."""
    title = (meta.title or "").strip()
    if not meta.artists:
        return [title] if title else []

    title_norm = _normalize_text(title)
    chosen_artists = [meta.artists[0]]
    for artist in meta.artists[1:]:
        artist_norm = _normalize_text(artist)
        if artist_norm and artist_norm not in title_norm:
            chosen_artists.append(artist)
        if len(chosen_artists) >= 2:
            break

    primary = f"{', '.join(chosen_artists)} - {title}"
    queries = [primary]

    core_title = _strip_parentheticals(title) or title
    fallback = " ".join(f"{meta.artists[0]} {core_title}".split())
    if _normalize_text(fallback) != _normalize_text(primary):
        queries.append(fallback)
    return queries


def _phrase_in_text(phrase: str, norm_text: str) -> bool:
    return bool(re.search(rf"\b{re.escape(phrase)}\b", norm_text))


def _artist_matches(artist: str, cand_title_norm: str, cand_chan_norm: str, cand_chan_compact: str) -> tuple[bool, bool]:
    """Return (in_channel, in_title) for an artist name."""
    artist_norm = _normalize_text(artist)
    if not artist_norm:
        return False, False
    artist_compact = artist_norm.replace(" ", "")
    in_channel = (
        _phrase_in_text(artist_norm, cand_chan_norm)
        or (len(artist_compact) >= 3 and artist_compact in cand_chan_compact)
    )
    in_title = _phrase_in_text(artist_norm, cand_title_norm)
    return in_channel, in_title


def score_youtube_candidate(entry: dict, meta: SpotifyTrackMeta, rank: int = 0) -> float:
    """Score a flat yt-dlp search entry against Spotify track metadata."""
    cand_title = entry.get("title") or ""
    cand_channel = entry.get("channel") or entry.get("uploader") or ""
    cand_dur = entry.get("duration")

    if entry.get("is_live") or entry.get("live_status") in ("is_live", "is_upcoming"):
        return -100.0

    score = 0.0

    # 1. Duration match (strongest signal against Shorts, intros, loops, covers).
    if meta.duration_sec and meta.duration_sec > 0:
        if cand_dur is None:
            score -= 15.0
        else:
            dur = float(cand_dur)
            diff = abs(dur - meta.duration_sec)
            if dur < 30 and meta.duration_sec >= 60:
                score -= 80.0
            elif diff <= 3:
                score += 45.0
            elif diff <= 8:
                score += 35.0
            elif diff <= 15:
                score += 20.0
            elif diff <= 30:
                score += 5.0
            elif diff <= 60:
                score -= 10.0
            elif diff <= 180:
                score -= 30.0
            else:
                score -= 60.0

    # 2. Title match.
    core_title = _strip_parentheticals(meta.title) or meta.title
    core_title_norm = _normalize_text(core_title)
    cand_title_norm = _normalize_text(cand_title)
    title_tokens = _tokenize(core_title)
    cand_title_tokens = _tokenize(cand_title)

    if title_tokens:
        recall = len(title_tokens & cand_title_tokens) / len(title_tokens)
        if recall == 0:
            score -= 50.0
        else:
            score += 35.0 * recall
    if core_title_norm and core_title_norm in cand_title_norm:
        score += 15.0

    # 3. Artist match (title or channel, including compact VEVO names).
    chan_stripped = re.sub(r"\s*-\s*topic$", "", cand_channel, flags=re.IGNORECASE)
    chan_stripped = re.sub(r"vevo$", "", chan_stripped.strip(), flags=re.IGNORECASE)
    cand_chan_norm = _normalize_text(chan_stripped)
    cand_chan_compact = cand_chan_norm.replace(" ", "")

    if meta.artists:
        primary_in_chan, primary_in_title = _artist_matches(
            meta.artists[0], cand_title_norm, cand_chan_norm, cand_chan_compact
        )
        if primary_in_chan or primary_in_title:
            if primary_in_chan:
                score += 25.0
            if primary_in_title:
                score += 15.0
        else:
            secondary_hit = any(
                any(_artist_matches(a, cand_title_norm, cand_chan_norm, cand_chan_compact))
                for a in meta.artists[1:]
            )
            score += 10.0 if secondary_hit else -30.0

    # 4. Official studio audio / artist channel bonuses.
    cand_chan_lower = cand_channel.strip().lower()
    cand_title_lower = cand_title.lower()
    if cand_chan_lower.endswith("- topic"):
        score += 25.0
    if "vevo" in cand_chan_lower:
        score += 12.0
    if "official audio" in cand_title_lower or "provided to youtube" in cand_title_lower:
        score += 15.0
    elif "official music video" in cand_title_lower or "official video" in cand_title_lower:
        score += 8.0
    elif "official lyric" in cand_title_lower:
        score += 6.0

    # 5. Penalize non-original variants unless the Spotify metadata itself contains them.
    meta_combined_norm = _normalize_text(f"{meta.title} {meta.artist_str}")
    variant_penalty = 0.0
    for phrase in UNWANTED_VARIANTS:
        if _phrase_in_text(phrase, cand_title_norm) and not _phrase_in_text(
            phrase, meta_combined_norm
        ):
            variant_penalty -= 25.0
            if variant_penalty <= -60.0:
                variant_penalty = -60.0
                break
    score += variant_penalty

    # 6. Gentle rank tie-breaker.
    score -= 1.5 * rank
    return score


def pick_best_youtube_match(entries: list[dict], meta: SpotifyTrackMeta) -> dict | None:
    """Return the highest-scoring playable YouTube search entry, or None."""
    playable = [e for e in (entries or []) if isinstance(e, dict) and (e.get("url") or e.get("id"))]
    if not playable:
        return None
    best_idx = max(
        range(len(playable)),
        key=lambda i: score_youtube_candidate(playable[i], meta, rank=i),
    )
    return playable[best_idx]


def score_text_search_candidate(entry: dict, query: str, rank: int = 0) -> float:
    """Score a flat yt-dlp search entry against a plain-text song search query."""
    cand_title = entry.get("title") or ""
    cand_channel = entry.get("channel") or entry.get("uploader") or ""
    cand_dur = entry.get("duration")

    if entry.get("is_live") or entry.get("live_status") in ("is_live", "is_upcoming"):
        return -100.0

    score = 0.0
    query_norm = _normalize_text(query)
    cand_title_norm = _normalize_text(cand_title)
    chan_stripped = re.sub(r"\s*-\s*topic$", "", cand_channel, flags=re.IGNORECASE)
    chan_stripped = re.sub(r"vevo$", "", chan_stripped.strip(), flags=re.IGNORECASE)
    cand_chan_norm = _normalize_text(chan_stripped)
    cand_chan_compact = cand_chan_norm.replace(" ", "")

    # 1. Duration sanity guards (avoid Shorts/clips and long mixes unless requested).
    if cand_dur is not None:
        dur = float(cand_dur)
        if dur < 30 and not any(_phrase_in_text(w, query_norm) for w in _SHORT_QUERY_KEYWORDS):
            score -= 70.0
        elif dur > 900 and not any(_phrase_in_text(w, query_norm) for w in _LONG_QUERY_KEYWORDS):
            score -= 40.0

    # 2. Token coverage across title and channel (including compact VEVO names).
    q_tokens = _tokenize(query)
    title_tokens = _tokenize(cand_title)
    chan_tokens = _tokenize(cand_chan_norm)
    combined_hits = {
        t
        for t in q_tokens
        if t in title_tokens or t in chan_tokens or (len(t) >= 3 and t in cand_chan_compact)
    }
    if q_tokens:
        title_recall = len(q_tokens & title_tokens) / len(q_tokens)
        combined_recall = len(combined_hits) / len(q_tokens)
        if combined_recall == 0:
            score -= 50.0
        else:
            score += 40.0 * title_recall + 25.0 * combined_recall
            if combined_recall == 1.0:
                score += 15.0

    # 3. Official studio audio / artist channel bonuses.
    cand_chan_lower = cand_channel.strip().lower()
    cand_title_lower = cand_title.lower()
    if cand_chan_lower.endswith("- topic"):
        score += 20.0
    if "vevo" in cand_chan_lower:
        score += 14.0
    if "official audio" in cand_title_lower or "provided to youtube" in cand_title_lower:
        score += 16.0
    elif "official music video" in cand_title_lower or "official video" in cand_title_lower:
        score += 12.0
    elif "official lyric" in cand_title_lower:
        score += 6.0

    # 4. Penalize mismatched variants (unwanted extras OR missing requested variants).
    variant_penalty = 0.0
    for phrase in UNWANTED_VARIANTS:
        in_cand = _phrase_in_text(phrase, cand_title_norm)
        in_query = _phrase_in_text(phrase, query_norm)
        if in_cand != in_query:
            variant_penalty -= 25.0
            if variant_penalty <= -60.0:
                variant_penalty = -60.0
                break
    score += variant_penalty

    # 5. Search rank decay.
    score -= 3.5 * rank
    return score


def pick_best_text_search_match(entries: list[dict], query: str) -> dict | None:
    """Return the highest-scoring playable YouTube entry for a text query, or None."""
    playable = [e for e in (entries or []) if isinstance(e, dict) and (e.get("url") or e.get("id"))]
    if not playable:
        return None
    best_idx = max(
        range(len(playable)),
        key=lambda i: score_text_search_candidate(playable[i], query, rank=i),
    )
    return playable[best_idx]
