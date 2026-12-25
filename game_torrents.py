"""
Game Torrent search for Truss Bot
---------------------------------
/torrent <game> searches The Pirate Bay (through the public, keyless
apibay.org JSON API) and returns at most two SAFE options for a game:
validated magnet links, filtered by health (a minimum seeder count),
relevance to the query, and uploader trust.

"Safety" here means:
- The link is always a magnet built from a validated 40-char info hash
  (never a scraped download page, never a random .exe).
- The Pirate Bay results only (Games category tree), and as a fallback
  when apibay is unreachable the canonical FitGirl/DODI repack sites
  (magnets taken from the post pages themselves).
- A seeder floor so users don't get dead links.
- Relevance scoring so near-miss titles ("Cyberpunk shopkeeper sim")
  don't outrank the real game, with a bonus for well-known repack groups
  and for the canonical repack sites.
- Results are capped, and a second result is only offered as a mirror
  when it is genuinely relevant.

Same pattern as movie_night.py / game_night.py: pure logic + a thin API
wrapper, so filtering/ranking is unit-testable without network or a
Discord session.
"""

import asyncio
import html
import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from urllib.parse import quote

import aiohttp
import discord

log = logging.getLogger("EpicBot.Torrents")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
# Public, keyless JSON API in front of The Pirate Bay's search.
APIBAY = "https://apibay.org/q.php"

# User-Agent rotation: apibay occasionally 403s one client, so a retry
# with a browser UA is cheap insurance.
_UAS = (
    "TrussBot/1.0 (+https://github.com/KraggerzZ/truss-bot)",
    "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) Gecko/20100101 Firefox/125.0",
)

# The Pirate Bay category ids for games: 400 is the parent "Games"
# category and 401-406 are its sub-categories (Windows, Mac, Linux,
# Android, iOS, other OS). apibay's cat=400 search already includes the
# sub-categories; the client-side check guards against mislabeled rows.
GAME_CATEGORIES = set(range(400, 407))

# Safety floor: a torrent needs at least this many seeders to be offered,
# so users don't get dead links.
MIN_SEEDERS = 5

# How many options to return: the best match plus, only when it passes the
# mirror relevance floor, one mirror.
MAX_RESULTS = 2

# A second result is only offered when its relevance (query-token coverage
# plus phrase bonus) strictly exceeds this — a weaker hit is dropped rather
# than shown as a misleading "mirror".
MIRROR_MIN_RELEVANCE = 0.5

# Uploader statuses on TPB that mean "this account has a history".
TRUSTED_STATUSES = {"vip", "trusted", "helper"}

# Fallback sources for when apibay's Cloudflare blocks the server's IP
# (GCP datacenter ranges get 403s): the canonical FitGirl and DODI repack
# sites. They expose a keyless WordPress REST search, and each post page
# carries its own magnet link, so safety filtering still applies.
REPACK_SITES = (
    ("FitGirl", "https://fitgirl-repacks.site"),
    ("DODI", "https://dodi-repacks.site"),
)
# Repack sites are trusted by definition (no seeders to measure).
REPACK_TRUST = {name for name, _ in REPACK_SITES}

# Well-known repack/release groups. Matching these (as whole tokens in the
# torrent name) is a mild trust signal, not a requirement.
KNOWN_GROUP_TOKENS = {
    "fitgirl", "dodi", "ggoys", "ggooy", "plaza", "codex", "cpy",
    "skidrow", "rune", "empress", "tenoke", "hoodlum", "razor1911",
    "gog", "kaos", "flt", "reload", "darksims",
}

# Name tokens that mark a torrent as an update/patch rather than a full
# game; penalized unless the user's query asked for it.
_UPDATE_TOKENS = {"update", "hotfix", "patch"}

# Identical queries within this window reuse the last result (polite to
# apibay, and repeated /torrent spam in one server can't hammer the API).
_CACHE_TTL = 600
# Hard cap on cached queries: once full, the entry with the oldest expiry
# is evicted to make room for a new one.
_CACHE_MAX_SIZE = 256

# Info hashes are 40 hex chars (BTIH v1). apibay's "no results" placeholder
# row uses an all-zero hash, which is rejected too.
_HASH_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_ZERO_HASH = "0" * 40


class TorrentError(Exception):
    """A user-facing torrent error with a friendly message."""


# ---------------------------------------------------------------------------
# Result model
# ---------------------------------------------------------------------------
@dataclass
class TorrentHit:
    name: str
    size: int            # bytes
    seeders: int | None  # None for repack-site hits (no seeders to measure)
    leechers: int | None
    info_hash: str       # 40-char hex, uppercase, validated
    magnet: str
    status: str          # TPB uploader status, lowercased ("" when unknown)
    category: int        # TPB category id
    added: int           # unix timestamp
    relevance: float = 0.0   # query-token coverage (0-1+), set when ranked
    score: float = 0.0       # full ranking score, set when ranked
    site: str = ""           # "" (apibay/TPB) or a REPACK_SITES name
    url: str = ""            # canonical page for repack-site hits


def build_magnet(info_hash: str, name: str) -> str:
    """Build a clean magnet link: validated hash + URL-encoded display name.

    No trackers are appended — modern clients find peers via DHT/PEX, and
    omitting third-party tracker URLs keeps the link minimal and safe.
    """
    return f"magnet:?xt=urn:btih:{info_hash.upper()}&dn={quote(name, safe='')}"


def format_size(num_bytes: int) -> str:
    """Human-readable size (GB/MB/KB with one decimal; B below that)."""
    if num_bytes >= 10 ** 9:
        return f"{num_bytes / 10 ** 9:.1f} GB"
    if num_bytes >= 10 ** 6:
        return f"{num_bytes / 10 ** 6:.1f} MB"
    if num_bytes >= 10 ** 3:
        return f"{num_bytes / 10 ** 3:.1f} KB"
    return f"{num_bytes} B"


# ---------------------------------------------------------------------------
# Parsing / normalization (pure)
# ---------------------------------------------------------------------------
def _normalize_hit(entry) -> TorrentHit | None:
    """Turn one raw apibay row into a TorrentHit, or None if unusable.

    Rejects: the 'no results' placeholder, invalid/zero info hashes,
    missing names, non-positive sizes, and unparseable numbers.
    """
    try:
        if str(entry.get("id", "0")) == "0":
            return None
        info_hash = (entry.get("info_hash") or "").strip().upper()
        if not _HASH_RE.match(info_hash) or info_hash == _ZERO_HASH:
            return None
        name = (entry.get("name") or "").strip()
        if not name:
            return None
        size = int(entry.get("size") or 0)
        if size <= 0:
            return None
        seeders = int(entry.get("seeders") or 0)
        leechers = int(entry.get("leechers") or 0)
        category = int(str(entry.get("category") or "0").strip() or 0)
        status = (entry.get("status") or "").strip().lower()
        added = int(entry.get("added") or 0)
    except (TypeError, ValueError):
        return None
    return TorrentHit(
        name=name, size=size, seeders=seeders, leechers=leechers,
        info_hash=info_hash, magnet=build_magnet(info_hash, name),
        status=status, category=category, added=added,
    )


def _token_list(text: str) -> list[str]:
    """Lowercased alphanumeric tokens, accent-stripped, in order."""
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.findall(r"[a-z0-9]+", text)


def _phrase_match(query_tokens: list[str], name_tokens: list[str]) -> bool:
    """True when the query's tokens appear contiguously in the torrent name."""
    n = len(query_tokens)
    if n == 0 or n > len(name_tokens):
        return False
    return any(name_tokens[i:i + n] == query_tokens
               for i in range(len(name_tokens) - n + 1))


def _score_hit(hit: TorrentHit, query: str) -> tuple[float, float]:
    """Return (ranking score, raw relevance) for one hit against a query.

    Relevance is the fraction of the query's tokens present in the torrent
    name (plus a bonus for an exact contiguous phrase). The ranking score
    adds small bonuses for trusted uploaders and known repack groups, and a
    penalty for update/patch torrents the user didn't ask for.
    """
    q_tokens = _token_list(query)
    n_tokens = _token_list(hit.name)
    n_set = set(n_tokens)
    q_set = set(q_tokens)
    coverage = len(q_set & n_set) / len(q_set) if q_set else 0.0
    relevance = coverage
    if _phrase_match(q_tokens, n_tokens):
        relevance += 0.5

    score = relevance
    if hit.status in TRUSTED_STATUSES:
        score += 0.1
    if n_set & KNOWN_GROUP_TOKENS:
        score += 0.1
    if hit.site in REPACK_TRUST:
        score += 0.15   # canonical repack site: trusted by definition
    if (_UPDATE_TOKENS & n_set) and not (_UPDATE_TOKENS & q_set):
        score -= 0.3
    # Tiny health tiebreaker: more seeders is marginally better, capped so
    # it can never outrank a relevance difference.
    if hit.seeders:
        score += min(hit.seeders, 500) / 5000.0
    return score, relevance


# ---------------------------------------------------------------------------
# Filtering / ranking (pure)
# ---------------------------------------------------------------------------
def rank_results(query: str, entries: list, min_seeders: int = MIN_SEEDERS,
                 max_results: int = MAX_RESULTS) -> list[TorrentHit]:
    """Filter raw apibay rows into up to `max_results` safe TorrentHits.

    Drops: the placeholder row, invalid hashes, non-game categories,
    hits below the seeder floor, and duplicate info hashes (keeping the
    healthiest copy). Then ranks by relevance + trust bonuses and keeps
    the best hit — plus a second hit only when its relevance strictly
    exceeds MIRROR_MIN_RELEVANCE (a genuine alternative, not junk).
    """
    hits: list[TorrentHit] = []
    for entry in entries or []:
        hit = _normalize_hit(entry)
        if hit is None:
            continue
        if hit.category not in GAME_CATEGORIES:
            continue
        if hit.seeders is not None and hit.seeders < min_seeders:
            continue
        hits.append(hit)

    for hit in hits:
        hit.score, hit.relevance = _score_hit(hit, query)
    return _final_select(hits, max_results)


def _final_select(hits: list[TorrentHit],
                  max_results: int = MAX_RESULTS) -> list[TorrentHit]:
    """Dedupe by info hash (keeping the healthiest copy), rank, and apply
    the mirror relevance floor and the result cap. Shared by the apibay
    and repack-site paths so both obey the same safety rules."""
    by_hash: dict[str, TorrentHit] = {}
    for hit in hits:
        if not hit.info_hash:
            continue
        prev = by_hash.get(hit.info_hash)
        if prev is None or (hit.seeders or 0) > (prev.seeders or 0):
            by_hash[hit.info_hash] = hit
    hits = list(by_hash.values())
    hits.sort(key=lambda h: (-h.score, -(h.seeders or 0), h.name.lower()))

    if not hits:
        return []
    top = hits[:1]
    if len(hits) > 1 and hits[1].relevance > MIRROR_MIN_RELEVANCE:
        top.append(hits[1])
    return top[:max_results]


# ---------------------------------------------------------------------------
# apibay access (thin wrapper — unit tests fake this function)
# ---------------------------------------------------------------------------
async def _apibay_get(query: str, cat: int | None = None) -> list:
    """GET one apibay search and return the parsed row list. Raises TorrentError."""
    params = {"q": query}
    if cat is not None:
        params["cat"] = str(cat)
    timeout = aiohttp.ClientTimeout(total=12)
    last_error = None
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for ua in _UAS:
            try:
                async with session.get(APIBAY, params=params,
                                       headers={"User-Agent": ua}) as resp:
                    if resp.status == 429:
                        raise TorrentError(
                            "The Pirate Bay is rate-limiting us right now — "
                            "try again in a minute.")
                    if resp.status == 403 or resp.status >= 500:
                        # Worth one retry with the next User-Agent.
                        last_error = f"HTTP {resp.status}"
                        continue
                    if resp.status >= 400:
                        raise TorrentError(
                            f"Torrent search failed (HTTP {resp.status}).")
                    data = await resp.json(content_type=None)
                if isinstance(data, list):
                    return data
                last_error = "unexpected payload"
            except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
                last_error = repr(exc)
    log.warning("apibay search failed for %r (cat=%s): %s", query, cat, last_error)
    raise TorrentError(
        "Couldn't reach The Pirate Bay right now — try again in a bit.")


# ---------------------------------------------------------------------------
# Repack-site fallback (FitGirl / DODI via their WordPress REST search)
# ---------------------------------------------------------------------------
# Post pages carry their own magnet link; sizes appear as "Repack Size:
# 4.1 GB" / "Game Size: 12 MB" style text.
_MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:([0-9a-fA-F]{40})")
_SIZE_RE = re.compile(r"size[^0-9]{0,20}([0-9][0-9.,]*)\s*(GB|MB|GiB)", re.I)
# DODI prefixes post titles with a post number ("2183- Hollow Knight ...").
_DODI_PREFIX_RE = re.compile(r"^\d+\s+-\s+")


def _extract_magnet_hash(page_html: str) -> str | None:
    """First valid, non-zero 40-char info hash on a repack post page."""
    m = _MAGNET_RE.search(page_html or "")
    if not m:
        return None
    info_hash = m.group(1).upper()
    return None if info_hash == _ZERO_HASH else info_hash


def _extract_size_bytes(page_html: str) -> int | None:
    """First 'size ... N GB/MB' mention on a repack post page, in bytes."""
    m = _SIZE_RE.search(page_html or "")
    if not m:
        return None
    try:
        value = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return int(value * (10 ** 9 if m.group(2).upper().startswith("G") else 10 ** 6))


async def _repack_search(base: str, query: str) -> list:
    """WordPress REST search on a repack site. Raises TorrentError."""
    timeout = aiohttp.ClientTimeout(total=12)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(f"{base}/wp-json/wp/v2/search",
                               params={"search": query, "per_page": "5"},
                               headers={"User-Agent": _UAS[1]}) as resp:
            if resp.status >= 400:
                raise TorrentError(f"repack search HTTP {resp.status}")
            data = await resp.json(content_type=None)
    if not isinstance(data, list):
        raise TorrentError("unexpected repack payload")
    return data


async def _repack_get(url: str) -> str:
    """Fetch one repack post page. Raises TorrentError."""
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url, headers={"User-Agent": _UAS[1]}) as resp:
            if resp.status >= 400:
                raise TorrentError(f"repack post HTTP {resp.status}")
            return await resp.text()


async def _repack_hits(query: str) -> tuple[list[TorrentHit], bool]:
    """Search the repack sites for `query`.

    Returns (ranked hits, whether any site was reachable). Repack sites
    have no seeders, so hits carry seeders=None and earn the repack trust
    bonus instead; the same relevance ranking, mirror floor, and result
    cap apply as on the apibay path.
    """
    candidates: list[TorrentHit] = []
    any_ok = False
    # Independent sites: search them concurrently (order preserved by
    # gather, so site attribution and ranking below are unchanged).
    search_results = await asyncio.gather(
        *(_repack_search(base, query) for _, base in REPACK_SITES),
        return_exceptions=True,
    )
    for (site, _base), results in zip(REPACK_SITES, search_results):
        if isinstance(results, Exception):
            log.warning("repack search failed for %r on %s: %s",
                        query, site, results)
            continue
        any_ok = True
        for item in results[:5]:
            title = html.unescape(str(item.get("title") or "")).strip()
            url = str(item.get("url") or "").strip()
            title = _DODI_PREFIX_RE.sub("", title)
            if not title or not url:
                continue
            candidates.append(TorrentHit(
                name=title, size=0, seeders=None, leechers=None,
                info_hash="", magnet="", status="", category=0, added=0,
                site=site, url=url,
            ))
    if not candidates:
        return [], any_ok

    # Rank by relevance first (cheap), then fetch posts for the best few
    # so we only pull pages we might actually show.
    for hit in candidates:
        hit.score, hit.relevance = _score_hit(hit, query)
    candidates.sort(key=lambda h: (-h.score, h.name.lower()))

    # Fetch the top posts concurrently, then keep ranked order and cap:
    # same selection as fetching one-by-one, just faster.
    pages = await asyncio.gather(
        *(_repack_get(hit.url) for hit in candidates[:4]),
        return_exceptions=True,
    )
    hits: list[TorrentHit] = []
    for hit, page in zip(candidates[:4], pages):
        if isinstance(page, Exception):
            log.warning("repack post fetch failed for %s: %s", hit.url, page)
            continue
        info_hash = _extract_magnet_hash(page)
        if not info_hash:
            continue
        hit.info_hash = info_hash
        hit.magnet = build_magnet(info_hash, hit.name)
        hit.size = _extract_size_bytes(page) or 0
        hits.append(hit)
        if len(hits) >= MAX_RESULTS:
            break
    return _final_select(hits), any_ok


# ---------------------------------------------------------------------------
# High-level search (cached)
# ---------------------------------------------------------------------------
# normalized query -> (expires_at, ranked hits)
_cache: dict[str, tuple[float, list[TorrentHit]]] = {}


def _cache_key(query: str) -> str:
    return " ".join(_token_list(query))


async def fetch_torrents(query: str, now: float | None = None) -> list[TorrentHit]:
    """Search for `query`; return up to MAX_RESULTS safe hits.

    Source chain: The Pirate Bay (apibay) first — Games category, then an
    unfiltered retry for miscategorized torrents — and, when apibay comes
    up empty or is unreachable (its Cloudflare blocks some datacenter IPs),
    the canonical FitGirl/DODI repack sites. The same safety rules apply
    on every path: validated hashes, relevance ranking, mirror floor,
    result cap. Results for an identical query are cached for _CACHE_TTL
    seconds. Raises TorrentError when nothing safe is found everywhere or
    every source is unreachable.
    """
    query = (query or "").strip()
    if not query:
        raise TorrentError(
            "Tell me what to search for, e.g. `/torrent hollow knight`.")
    if len(query) > 100:
        query = query[:100]

    current = time.time() if now is None else now
    key = _cache_key(query)
    cached = _cache.get(key)
    apibay_ok = True
    repack_ok = True
    if cached is not None and cached[0] > current:
        hits = cached[1]
    else:
        hits: list[TorrentHit] = []
        try:
            entries = await _apibay_get(query, cat=400)
            hits = rank_results(query, entries)
            if not hits:
                # Miscategorization fallback: retry without the category
                # filter.
                entries = await _apibay_get(query)
                hits = rank_results(query, entries)
        except TorrentError:
            apibay_ok = False
            hits = []
        if not hits:
            hits, repack_ok = await _repack_hits(query)
        # Cache empty results too when at least one source answered, so a
        # repeated doomed query doesn't re-hit the API. But never cache an
        # empty result when every source was unreachable (down != no
        # results), so the next attempt can retry the sources.
        if apibay_ok or repack_ok:
            # Prune expired entries first.
            for stale in [k for k, (exp, _) in _cache.items() if exp <= current]:
                del _cache[stale]
            # Then make room under the cap by evicting oldest expiries.
            while len(_cache) >= _CACHE_MAX_SIZE and key not in _cache:
                oldest = min(_cache, key=lambda k: _cache[k][0])
                del _cache[oldest]
            _cache[key] = (current + _CACHE_TTL, hits)

    if not hits:
        if not apibay_ok and not repack_ok:
            raise TorrentError(
                "Couldn't reach any torrent source right now (The Pirate "
                "Bay, FitGirl, DODI) — try again in a bit.")
        raise TorrentError(
            f"No safe matches for **{query}** on The Pirate Bay or the "
            "repack sites. Try the game's full title.")
    return hits


# ---------------------------------------------------------------------------
# Discord presentation
# ---------------------------------------------------------------------------
COLOR_TORRENT = discord.Color(0x14B8A6)  # teal


def build_result_embed(hit: TorrentHit) -> discord.Embed:
    """One result: torrent name, health/trust facts, and the magnet link."""
    embed = discord.Embed(title=hit.name[:250], color=COLOR_TORRENT,
                          description=f"```\n{hit.magnet}\n```")
    size = format_size(hit.size) if hit.size else "\u2014"
    if hit.seeders is None:
        # Repack-site hit: no seeders to measure; the site is the trust.
        health = "n/a (repack site)"
        source = f"[{hit.site}]({hit.url})" if hit.url else hit.site
    else:
        trust = (f" · {hit.status} uploader"
                 if hit.status in TRUSTED_STATUSES else "")
        health = f"\u2b06 {hit.seeders} / \u2b07 {hit.leechers}"
        source = f"The Pirate Bay{trust}"
    embed.add_field(name="Size", value=size, inline=True)
    embed.add_field(name="Health", value=health, inline=True)
    embed.add_field(name="Source", value=source, inline=True)
    embed.set_footer(
        text="Magnet link — paste it into qBittorrent, Transmission, etc. "
             "It's peer-to-peer: only run files from uploaders you trust.")
    return embed
