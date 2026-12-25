#!/usr/bin/env python3
"""
Epic Games Free Game Bot + Music + Movie Night + Game Night + Torrents
-----------------------------------------------------------------------
A Discord bot that keeps you posted on the latest free games from the
Epic Games Store, doubles as a music bot (YouTube/Spotify links streamed
into a voice channel), runs movie-night votes (TMDb candidates, button
vote, scheduled watch party), runs game-night votes: pick co-op, party,
surprise, or free browser games, vote with buttons, and schedule the
winning game as a Discord Scheduled Event, and finds safe magnet links
for torrented games (/torrent, The Pirate Bay via apibay.org).

100% free & open source. Uses Epic's public unauthenticated store API,
public YouTube/Spotify endpoints, TMDb's free API tier (TMDB_API_KEY in
.env) and RAWG's free API tier (RAWG_API_KEY in .env; game night's
browser mode works without any key). Music playback requires ffmpeg.
"""

import argparse
import asyncio
import io
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import aiohttp
import discord
import yt_dlp
from discord import app_commands
from dotenv import load_dotenv

from game_night import (
    GAME_GENRES,
    GAME_MODES,
    GameError,
    GameVote,
    GameVoteView,
    GameWinnerView,
    build_vote_embed as build_game_vote_embed,
    build_winner_embed as build_game_winner_embed,
    compute_winner as compute_game_winner,
    fetch_candidates as fetch_game_candidates,
    fetch_extras as fetch_game_extras,
)
from game_torrents import (
    TorrentError,
    build_result_embed as build_torrent_embed,
    fetch_torrents,
)
from movie_night import (
    DEFAULT_VOTE_HOURS,
    GENRES,
    MovieError,
    MovieVote,
    VoteView,
    WinnerView,
    _ts,
    build_vote_embed,
    build_winner_embed,
    compute_winner,
    fetch_candidates,
    fetch_extras,
)
from radio import (
    RadioError,
    RadioStation,
    search_radio_stations,
)
from spotify import (
    SpotifyError,
    SpotifyTrackMeta,
    build_youtube_search_queries,
    fetch_spotify_metadata,
    is_spotify_input,
    is_url,
    pick_best_text_search_match,
    pick_best_youtube_match,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("EpicBot")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
TOKEN = os.getenv("DISCORD_TOKEN")

# Free TMDb API key for movie-night candidates. Get one at
# https://www.themoviedb.org/settings/api (Developer role, instant).
TMDB_API_KEY = os.getenv("TMDB_API_KEY")

# Free RAWG API key for game-night candidates (coop/party/surprise modes).
# Get one at https://rawg.io/apidocs (instant, free, non-commercial).
# Game night's browser mode works without any key.
RAWG_API_KEY = os.getenv("RAWG_API_KEY")

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "bot_config.json"

# Public Epic Games Store free-games endpoint (no auth required).
API_URL = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
EPIC_LOCALE = os.getenv("EPIC_LOCALE", "en-US")
EPIC_COUNTRY = os.getenv("EPIC_COUNTRY", "US")
API_PARAMS = {
    "locale": EPIC_LOCALE,
    "country": EPIC_COUNTRY,
    "allowCountries": EPIC_COUNTRY,
}
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# How often (in seconds) to check for a new free game.
CHECK_INTERVAL_SECONDS = 3600

# Discord embed accent colors.
COLOR_FREE = discord.Color(0x3B82F6)     # blue
COLOR_UPCOMING = discord.Color(0xF59E0B) # amber
COLOR_ERROR = discord.Color(0xEF4444)    # red
COLOR_MUSIC = discord.Color(0x1DB954)    # green (music)

# --- Music settings ---------------------------------------------------------
# ffmpeg is required to decode audio for voice playback. Override with FFMPEG_PATH.
# System locations are preferred over whatever happens to be first on PATH,
# so the bot keeps working even if a PATH-managed ffmpeg disappears.
FFMPEG_PATH = (
    os.getenv("FFMPEG_PATH")
    or next((p for p in ("/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg",
                         "/opt/homebrew/bin/ffmpeg") if os.path.exists(p)), None)
    or shutil.which("ffmpeg")
)

# Reconnect flags for live internet radio streams played directly by ffmpeg.
FFMPEG_STREAM_BEFORE_OPTS = (
    "-rw_timeout 5000000 -reconnect 1 -reconnect_streamed 1 "
    "-reconnect_delay_max 3 -reconnect_at_eof 1 -nostdin"
)

# Live radio goes through BufferedStreamAudio below, not FFmpegPCMAudio:
# discord.py's AudioPlayer calls read() every 20ms and treats a short read
# as end-of-stream, so a network hiccup on a plain MP3/HLS stream shows up
# as a skip (or a premature stop). A background thread fills a jitter
# buffer ahead of the player instead; read() waits for data and pads
# brief underflows with silence rather than dropping frames.
_STREAM_FRAME_SIZE = 3840  # 20ms of 48kHz stereo s16le PCM
_STREAM_PREFILL_FRAMES = 50  # ~1s of cushion before the first frame
_STREAM_MAX_BUFFERED_FRAMES = 150  # cap at ~3s so pause/stop stay snappy
_STREAM_UNDERFLOW_WAIT = 0.25


class BufferedStreamAudio(discord.AudioSource):
    """FFmpeg -> PCM audio source with a pre-filled jitter buffer."""

    def __init__(self, source, *, executable, before_options=None):
        args = [executable]
        if before_options:
            args.extend(shlex.split(before_options))
        args.extend((
            "-i", source,
            "-f", "s16le", "-ar", "48000", "-ac", "2",
            "-loglevel", "warning", "-blocksize", str(io.DEFAULT_BUFFER_SIZE),
            "pipe:1",
        ))
        try:
            self._process = subprocess.Popen(
                args, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            raise discord.ClientException(f"Could not start ffmpeg: {exc}") from exc
        self._cond = threading.Condition()
        self._frames: deque[bytes] = deque()
        self._stopped = False
        self._producer_done = False
        self._prefilled = False
        self._thread = threading.Thread(
            target=self._produce, name="radio-stream-buffer", daemon=True)
        self._thread.start()

    def _produce(self):
        try:
            stdout = self._process.stdout
            while not self._stopped:
                frame = bytearray()
                while len(frame) < _STREAM_FRAME_SIZE:
                    chunk = stdout.read(_STREAM_FRAME_SIZE - len(frame))
                    if not chunk:
                        break
                    frame.extend(chunk)
                if len(frame) < _STREAM_FRAME_SIZE:
                    break  # EOF: drop the partial frame
                with self._cond:
                    while (len(self._frames) >= _STREAM_MAX_BUFFERED_FRAMES
                           and not self._stopped):
                        self._cond.wait(timeout=1.0)
                    if self._stopped:
                        break
                    self._frames.append(bytes(frame))
                    self._cond.notify_all()
        except Exception:
            pass
        finally:
            with self._cond:
                self._producer_done = True
                self._cond.notify_all()

    def read(self):
        with self._cond:
            if not self._prefilled:
                # Wait for a ~1s cushion (or EOF/stop) before first frame.
                deadline = time.monotonic() + 3.0
                while (len(self._frames) < _STREAM_PREFILL_FRAMES
                       and not self._producer_done and not self._stopped):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(timeout=min(remaining, _STREAM_UNDERFLOW_WAIT))
                self._prefilled = True
            deadline = time.monotonic() + _STREAM_UNDERFLOW_WAIT
            while not self._frames and not self._producer_done and not self._stopped:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
            if self._frames:
                return self._frames.popleft()
            if self._producer_done or self._stopped:
                return b""
            # Brief underflow: keep the player's 20ms pacing with silence
            # instead of returning b'' (which ends playback).
            return bytes(_STREAM_FRAME_SIZE)

    def cleanup(self):
        with self._cond:
            self._stopped = True
            self._cond.notify_all()
        try:
            self._process.kill()
        except Exception:
            pass
        if self._process.stdout is not None:
            try:
                self._process.stdout.close()
            except Exception:
                pass
        try:
            self._process.wait(timeout=2)
        except Exception:
            pass
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)

# Cap how many videos we pull from a YouTube playlist in one go.
MAX_PLAYLIST_ITEMS = 100

# Where downloaded track audio is cached. Files are kept across restarts
# (keyed by YouTube video id) so replays and prefetch hits skip the
# ~2-8s yt-dlp extraction entirely; see _yt_download_sync.
AUDIO_CACHE_DIR = BASE_DIR / "audio_cache"

# Audio format to request from yt-dlp: prefer the lowest-bitrate
# audio-only stream (<=128k, ~2MB per 3min song) so transfer is as
# short as possible on a slow VM link; fall back to <=160k, then any
# audio-only stream. (Previously "bestaudio/best" picked ~135k-320k
# streams, doubling transfer time on the first play.)
YDL_FORMAT = "bestaudio[abr<=128]/bestaudio[abr<=160]/bestaudio/best"

# Cap on the persistent audio cache, in bytes. Oldest files are evicted
# (LRU by mtime) once the cache grows past this. Override with
# AUDIO_CACHE_MAX_BYTES in .env.
try:
    AUDIO_CACHE_MAX_BYTES = int(os.getenv("AUDIO_CACHE_MAX_BYTES", str(2 * 1024**3)))
except ValueError:
    AUDIO_CACHE_MAX_BYTES = 2 * 1024**3

# How many seconds to give a streaming yt-dlp pipe to prove itself
# (still running after this grace) before falling back to a file
# download. Healthy extractions take 2-8s, so a process that exits
# within this window has failed (dead video / format error).
STREAM_GRACE_SECONDS = 3.0

# Files in the audio cache are named "<video_id>.<ext>" (plus a
# "<video_id>.json" sidecar with title/duration). Anything else in the
# directory (partial downloads, old uuid-named files) is disposable.
CACHE_FILE_RE = re.compile(r"^([A-Za-z0-9_-]{11})\.(webm|m4a|mp3|ogg|opus|flac)$")

YDL_FLAT_OPTS = {"quiet": True, "no_warnings": True, "extract_flat": True}

# How long (seconds) to stay in the voice channel after the queue empties,
# before disconnecting. 0 = leave immediately. Override with VOICE_LINGER_SECONDS.
VOICE_LINGER_SECONDS = int(os.getenv("VOICE_LINGER_SECONDS", "300"))

# How long (seconds) to keep playing in a voice channel with no non-bot
# listeners before leaving. The timer starts when the channel becomes
# empty (not when the bot joins) and resets if someone rejoins.
# Override with VOICE_EMPTY_SECONDS.
VOICE_EMPTY_SECONDS = int(os.getenv("VOICE_EMPTY_SECONDS", "300"))

# How many upcoming tracks the prefetch worker keeps downloaded at most,
# so a huge playlist doesn't fill the disk before it's played. With
# ~2MB tracks the persistent cache makes a deeper look-ahead cheap.
try:
    MAX_PREFETCH_AHEAD = int(os.getenv("MAX_PREFETCH_AHEAD", "4"))
except ValueError:
    MAX_PREFETCH_AHEAD = 4


def load_config():
    """Load the persisted bot config (announcement channel, last announced)."""
    if CONFIG_FILE.exists():
        try:
            return json.loads(CONFIG_FILE.read_text())
        except Exception as exc:
            log.warning("Could not read config file: %s", exc)
    return {}


def save_config(cfg):
    """Persist the bot config to disk (atomically, via a temp file)."""
    try:
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2))
        os.replace(tmp, CONFIG_FILE)
    except Exception as exc:
        log.warning("Could not save config file: %s", exc)


config = load_config()

# ---------------------------------------------------------------------------
# Epic Games Store API
# ---------------------------------------------------------------------------
async def fetch_free_games():
    """Fetch the raw free-games feed from the Epic Games Store API."""
    # Generous bound so a hung connection can't stall /free, /next, or the
    # hourly check forever; callers already turn failures into a retry hint.
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            API_URL, params=API_PARAMS, headers={"User-Agent": USER_AGENT}
        ) as resp:
            resp.raise_for_status()
            return await resp.json()


def _parse_date(raw):
    """Parse an ISO-8601 timestamp like '2026-12-10T16:00:00.000Z'."""
    if not raw:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(raw.replace("Z", ""), fmt)
        except ValueError:
            continue
    return None


def _parse_promo_window(promo):
    """Return (start, end) datetimes for a promotion block, or None."""
    for offer in promo.get("promotionalOffers") or []:
        start = _parse_date(offer.get("startDate"))
        end = _parse_date(offer.get("endDate"))
        if start and end:
            return start, end
    return None


def _pick_image(key_images):
    """Pick the best image URL from a list of key images (wide preferred)."""
    if not key_images:
        return None
    for t in ("OfferImageWide", "DieselStoreFrontWide", "OfferImage", "OfferImageTall"):
        for img in key_images:
            if img.get("type") == t and img.get("url"):
                return img["url"]
    for img in key_images:
        if img.get("url"):
            return img["url"]
    return None


def _valid_slug(slug):
    """Return True if the slug looks like a real store slug (not a placeholder)."""
    if not slug:
        return False
    return bool(re.fullmatch(r"[a-zA-Z0-9_\-]+", slug))


def _build_game(el, start, end):
    """Build a normalized game dict from a raw feed element."""
    slug = el.get("productSlug") or ""
    # Epic uses the literal "[]" as a placeholder for unrevealed/mystery games.
    link = f"https://store.epicgames.com/en-US/p/{slug}" if _valid_slug(slug) else None
    return {
        "title": el.get("title") or "Unknown game",
        "description": el.get("description") or "",
        "image": _pick_image(el.get("keyImages") or []),
        "link": link,
        "slug": slug,
        "start": start,
        "end": end,
    }


def parse_free_games(elements):
    """Split the feed into (current_free_games, upcoming_free_games)."""
    current = []
    upcoming = []
    for el in elements:
        promotions = el.get("promotions") or {}
        # A game with an active promotional offer is currently free.
        for promo in promotions.get("promotionalOffers") or []:
            start, end = _parse_promo_window(promo)
            if start and end:
                current.append(_build_game(el, start, end))
                break
        # A game with an upcoming promotional offer will be free later.
        for promo in promotions.get("upcomingPromotionalOffers") or []:
            start, end = _parse_promo_window(promo)
            if start and end:
                upcoming.append(_build_game(el, start, end))
                break
    return current, upcoming


# Short-lived cache for get_free_games(): /free and /next (and a rapid
# second hourly check) otherwise re-fetch the same feed. Free games rotate
# weekly, so 5 minutes of staleness is invisible to users but saves a
# network round-trip on repeat lookups. Failures are never cached.
FREE_GAMES_CACHE_TTL = 300
_free_games_cache: tuple[float, tuple, tuple] | None = None


async def get_free_games():
    """Return (current_free_games, upcoming_free_games)."""
    global _free_games_cache
    if _free_games_cache is not None:
        fetched_at, current, upcoming = _free_games_cache
        if time.monotonic() - fetched_at < FREE_GAMES_CACHE_TTL:
            return current, upcoming
    data = await fetch_free_games()
    elements = (
        data.get("data", {})
        .get("Catalog", {})
        .get("searchStore", {})
        .get("elements", [])
    )
    parsed = parse_free_games(elements)
    _free_games_cache = (time.monotonic(), parsed[0], parsed[1])
    return parsed

# ---------------------------------------------------------------------------
# Embeds
# ---------------------------------------------------------------------------
def _format_window(start, end):
    """Format a claim window as a readable human string (UTC)."""
    def fmt(dt):
        return dt.strftime("%b %d, %Y \u00b7 %I:%M %p UTC")
    return f"{fmt(start)} \u2192 {fmt(end)}"


def build_free_game_embed(game, is_upcoming=False):
    """Build a Discord embed for a single free game."""
    color = COLOR_UPCOMING if is_upcoming else COLOR_FREE
    title = (game["title"] or "Unknown game")[:100]
    description = (game["description"] or "No description available.")[:400]
    label = "\u23f3 Upcoming free game" if is_upcoming else "\U0001f381 Free game"

    link = game["link"]
    body = f"{label}.\n\n{description}"
    if link:
        body += f"\n\n[\U0001f3ae Open in Epic Games Store]({link})"
    else:
        body += "\n\n*This game will be announced closer to its release date.*"

    embed = discord.Embed(title=title, color=color, description=body[:4000])
    embed.add_field(
        name="\U0001f4c5 Claimable",
        value=_format_window(game["start"], game["end"]),
        inline=False,
    )
    if link:
        embed.add_field(name="\U0001f50f Store", value=link, inline=True)
    if game["image"]:
        embed.set_image(url=game["image"])
    embed.set_footer(text="Epic Games Free Games")
    return embed

# ---------------------------------------------------------------------------
# Music (YouTube / Spotify playback)
# ---------------------------------------------------------------------------
class MusicError(Exception):
    """A user-facing music error with a friendly message."""


@dataclass
class Track:
    """A queued song: source link and display metadata, plus (once playing)
    the local audio file yt-dlp downloaded for it."""
    url: str | None                 # YouTube watch URL (None until matched for Spotify playlists)
    title: str
    source: str                     # "YouTube", "YouTube Search", "Spotify", or "Radio"
    duration: int | None = None
    requester: str = ""
    thumbnail: str | None = None
    filepath: str | None = None     # local audio file (prefetched before playback)
    spotify_meta: SpotifyTrackMeta | None = None
    dl_future: asyncio.Future | None = None  # resolved when a prefetch download finishes
    dl_failed: bool = False                  # True once a download attempt has failed
    stream_proc: subprocess.Popen | None = None  # yt-dlp pipe process (streaming plays only)
    is_stream: bool = False         # True for live internet radio streams (no local download)
    radio_station: RadioStation | None = None


def _fmt_duration(seconds):
    """Format a duration in seconds as m:ss (or h:mm:ss)."""
    if not seconds:
        return "\u2014"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _yt_extract_sync(url, opts):
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


async def _yt_extract(url, opts):
    """Run a (blocking) yt-dlp extraction without stalling the event loop."""
    return await asyncio.to_thread(_yt_extract_sync, url, opts)


async def _match_spotify_track_on_youtube(meta: SpotifyTrackMeta):
    """Search YouTube for a Spotify track and pick the highest-scoring match."""
    queries = build_youtube_search_queries(meta)
    last_exc = None
    for query in queries:
        try:
            res = await _yt_extract(f"ytsearch5:{query}", YDL_FLAT_OPTS)
        except Exception as exc:
            last_exc = exc
            continue
        entries = [e for e in (res.get("entries") or []) if e]
        best = pick_best_youtube_match(entries, meta)
        if not best:
            continue
        yt_url = best.get("url") or (
            f"https://www.youtube.com/watch?v={best['id']}" if best.get("id") else None
        )
        if yt_url:
            return yt_url, best.get("duration") or meta.duration_sec, best.get("title")
    if last_exc is not None:
        raise MusicError(f"Couldn't search YouTube for '{meta.display_title}': {last_exc}") from last_exc
    raise MusicError(f"Couldn't find a matching YouTube video for '{meta.display_title}'.")


def _is_youtube_url(url: str) -> bool:
    """True for youtube.com / youtu.be links (used to label the source)."""
    host = re.sub(r"^https?://", "", url, flags=re.I).split("/", 1)[0].lower()
    return host == "youtu.be" or host.endswith("youtube.com")


def _video_id_from_url(url: str) -> str | None:
    """Extract the YouTube video id from a watch / short / embed / live URL."""
    if not url:
        return None
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/|/live/|/v/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


def _is_cache_file(path) -> bool:
    """True if `path` names a persistent-cache audio file (kept across plays)."""
    return bool(path) and bool(CACHE_FILE_RE.match(os.path.basename(str(path))))


def _cache_lookup(track):
    """Return a cached audio file for `track`'s video id, or None.

    Cache hits skip yt-dlp extraction entirely, so a replay starts in
    well under a second. Metadata (title/duration) is restored from
    the sidecar written when the file was first downloaded.
    """
    vid = _video_id_from_url(track.url or "")
    if not vid or not AUDIO_CACHE_DIR.exists():
        return None
    try:
        # One stat per matching entry (scandir + cached stat), newest first:
        # same selection as before, without re-statting every candidate.
        with os.scandir(AUDIO_CACHE_DIR) as entries:
            best = None
            for entry in entries:
                if not entry.name.startswith(f"{vid}.") or entry.name.endswith((".part", ".ytdl", ".json")):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                if st.st_size > 0 and (best is None or st.st_mtime > best[0]):
                    best = (st.st_mtime, entry.path)
        if best is None:
            return None
        path = best[1]
    except OSError:
        return None
    sidecar = AUDIO_CACHE_DIR / f"{vid}.json"
    try:
        if sidecar.exists():
            meta = json.loads(sidecar.read_text())
            if not track.title and meta.get("title"):
                track.title = meta["title"]
            if not track.duration and meta.get("duration"):
                track.duration = meta["duration"]
    except Exception:
        pass
    log.info("Audio cache hit for %s (%s)", vid, os.path.basename(path))
    return path


def _write_cache_sidecar(path, info):
    """Record title/duration next to a freshly downloaded cache file."""
    try:
        if Path(path).parent != AUDIO_CACHE_DIR.resolve() and \
                not str(path).startswith(str(AUDIO_CACHE_DIR)):
            return  # only cache files get sidecars
        m = CACHE_FILE_RE.match(os.path.basename(str(path)))
        if not m:
            return
        AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        (AUDIO_CACHE_DIR / f"{m.group(1)}.json").write_text(json.dumps({
            "title": info.get("title") or "",
            "duration": info.get("duration"),
        }))
    except Exception:
        pass


def _evict_audio_cache(protect=None):
    """Drop the oldest cache files until under AUDIO_CACHE_MAX_BYTES.

    Files touched in the last minute are kept: they are the track
    currently playing or the prefetched next ones. `protect` (the file
    just downloaded) is never evicted.
    """
    try:
        entries = []
        with os.scandir(AUDIO_CACHE_DIR) as it:
            for entry in it:
                try:
                    if not entry.is_file():
                        continue
                    if not entry.name.endswith((".webm", ".m4a", ".mp3", ".ogg", ".opus", ".flac")):
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                entries.append((entry.path, st.st_size, st.st_mtime))
        total = sum(size for _, size, _ in entries)
        if total <= AUDIO_CACHE_MAX_BYTES:
            return
        now = time.time()
        for path, size, mtime in sorted(entries, key=lambda e: e[2]):
            if total <= AUDIO_CACHE_MAX_BYTES:
                break
            if path == str(protect) or now - mtime < 60:
                continue
            try:
                os.unlink(path)
                total -= size
            except OSError:
                continue
            sidecar = os.path.splitext(path)[0] + ".json"
            try:
                os.unlink(sidecar)
            except OSError:
                pass
    except OSError:
        pass


def _kill_stream_proc(track):
    """Kill a track's yt-dlp pipe process, if any (idempotent)."""
    proc = getattr(track, "stream_proc", None)
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass
    if proc is not None:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass
        try:
            proc.wait(timeout=2)
        except Exception:
            pass
    track.stream_proc = None


async def _search_youtube_text(query: str):
    """Search YouTube for a plain-text song query and pick the best match."""
    try:
        res = await _yt_extract(f"ytsearch5:{query}", YDL_FLAT_OPTS)
    except Exception as exc:
        raise MusicError(f"Couldn't search YouTube for '{query}': {exc}") from exc
    entries = [e for e in (res.get("entries") or []) if e]
    best = pick_best_text_search_match(entries, query)
    if not best:
        raise MusicError(f"Couldn't find any YouTube results for '{query}'.")
    vid = best.get("id")
    yt_url = best.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else None)
    if not yt_url:
        raise MusicError(f"Couldn't find any YouTube results for '{query}'.")
    thumbs = best.get("thumbnails") or []
    thumbnail = (
        best.get("thumbnail")
        or (thumbs[-1].get("url") if thumbs and isinstance(thumbs[-1], dict) else None)
        or (f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else None)
    )
    return yt_url, best.get("title") or query, best.get("duration"), thumbnail


async def resolve_track(query, requester):
    """Turn a pasted link or plain-text song query into a list of Track objects.

    - Spotify track/album/playlist -> metadata via public Spotify endpoints,
      matched to the best corresponding YouTube upload (lazy for collections).
    - Plain-text query (e.g. "drake headlines") -> top YouTube search results,
      scored to pick the best song upload.
    - YouTube playlist -> every video in it (capped at MAX_PLAYLIST_ITEMS).
    - Any other link yt-dlp understands (YouTube video, etc.) -> single track.

    Returns (tracks, note) where note is an optional extra remark.
    """
    query = query.strip()
    if not query:
        raise MusicError("Give me a song name or a YouTube/Spotify link.")

    if is_spotify_input(query):
        try:
            kind, metas, collection_name, truncated = await fetch_spotify_metadata(
                query, USER_AGENT, max_items=MAX_PLAYLIST_ITEMS
            )
        except SpotifyError as exc:
            raise MusicError(str(exc)) from exc

        if kind == "track":
            meta = metas[0]
            # The YouTube match is resolved lazily by the player / prefetch
            # worker instead of here, so /play responds without waiting on
            # a YouTube search.
            track = Track(
                url=None,
                title=meta.display_title,
                source="Spotify",
                duration=meta.duration_sec,
                requester=requester,
                thumbnail=meta.thumbnail,
                spotify_meta=meta,
            )
            return [track], None

        tracks = [
            Track(
                url=None,
                title=m.display_title,
                source="Spotify",
                duration=m.duration_sec,
                requester=requester,
                thumbnail=m.thumbnail,
                spotify_meta=m,
            )
            for m in metas
        ]
        note = f" from **{collection_name}** (Spotify {kind})" if collection_name else ""
        if truncated:
            note += f" (truncated to the first {MAX_PLAYLIST_ITEMS} tracks)"
        return tracks, note or None

    if not is_url(query):
        yt_url, title, duration, thumbnail = await _search_youtube_text(query)
        track = Track(
            url=yt_url,
            title=title,
            source="YouTube Search",
            duration=duration,
            requester=requester,
            thumbnail=thumbnail,
        )
        return [track], None

    url = query
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    # YouTube playlist (or anything else yt-dlp can expand as a playlist).
    if "list=" in url or "/playlist/" in url:
        try:
            res = await _yt_extract(url, {**YDL_FLAT_OPTS, "noplaylist": False})
        except Exception as exc:
            raise MusicError(f"Couldn't read that playlist: {exc}") from exc
        entries = [e for e in (res.get("entries") or []) if e]
        if not entries:
            raise MusicError("That playlist looks empty.")
        tracks = []
        for entry in entries[:MAX_PLAYLIST_ITEMS]:
            vurl = entry.get("url") or (
                f"https://www.youtube.com/watch?v={entry['id']}" if entry.get("id") else None
            )
            if vurl:
                tracks.append(Track(
                    url=vurl,
                    title=entry.get("title") or "Untitled",
                    source="YouTube",
                    duration=entry.get("duration"),
                    requester=requester,
                ))
        if not tracks:
            raise MusicError("No playable videos found in that playlist.")
        note = None
        if len(entries) > MAX_PLAYLIST_ITEMS:
            note = f" (playlist truncated to the first {MAX_PLAYLIST_ITEMS} videos)"
        return tracks, note

    # Single video / anything else yt-dlp supports. Queue it straight away
    # without a separate extraction pass: the download resolves title and
    # duration and fetches the audio in one step, which shaves ~2s off
    # time-to-playback for the most common kind of request.
    track = Track(
        url=url,
        title="",  # filled in from the video metadata at download time
        source="YouTube" if _is_youtube_url(url) else "Web",
        requester=requester,
    )
    return [track], None


def _is_unavailable_error(exc) -> bool:
    """True when yt-dlp failed because the video itself is gone (deleted,
    private, or region-locked) -- as opposed to a network/temporary error."""
    msg = str(exc).lower()
    return any(m in msg for m in (
        "video unavailable",
        "this video is not available",
        "has been removed",
        "is private",
        "not available in your country",
        "members-only",
    ))


def _yt_download_sync(track):
    """Download a track's audio to a local file and return its path.

    Why download instead of streaming the URL directly: Google's CDN rejects
    stream URLs fetched by anything other than yt-dlp's own client (403
    Forbidden), so handing the URL straight to ffmpeg fails. yt-dlp's
    downloader satisfies those requirements, so we download the audio and
    play the local file.

    Files are named by video id in the persistent audio cache, so a
    repeat play (or a prefetch that already ran) is a cache hit and
    skips yt-dlp extraction entirely.
    """
    cached = _cache_lookup(track)
    if cached:
        return cached
    AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": YDL_FORMAT,
        # Faster, more resilient downloads: parallel fragments plus bounded
        # retries keep a flaky connection from truncating a track (which
        # would make playback -- and the queue -- end early).
        "concurrent_fragment_downloads": 8,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 10,
        "force_ipv4": True,
        # Deterministic name keyed by video id: enables the cache lookup
        # above and lets yt-dlp reuse a completed file on retry.
        "outtmpl": str(AUDIO_CACHE_DIR / "%(id)s.%(ext)s"),
    }
    started = time.monotonic()
    with yt_dlp.YoutubeDL(opts) as ydl:
        try:
            info = ydl.extract_info(track.url, download=True)
        except Exception as exc:
            # Playlist entries sometimes point at videos that were deleted,
            # made private, or region-locked since the playlist was made.
            # Fall back to a YouTube search on the title so one dead entry
            # doesn't drop a song from the queue.
            if not (track.title and _is_unavailable_error(exc)):
                raise
            log.info(
                "Video unavailable for '%s' \u2014 trying a YouTube search fallback.",
                track.title,
            )
            try:
                info = ydl.extract_info(f"ytsearch1:{track.title}", download=True)
            except Exception:
                raise exc
            if info.get("webpage_url"):
                track.url = info["webpage_url"]
        downloads = info.get("requested_downloads") or []
        path = downloads[0].get("filepath") if downloads else info.get("filepath")
        if not path:
            path = ydl.prepare_filename(info)
        if not path or not os.path.exists(path):
            raise MusicError("Couldn't download the audio for that track.")
        if not track.duration and info.get("duration"):
            track.duration = info["duration"]
        if not track.title and info.get("title"):
            track.title = info["title"]
        _write_cache_sidecar(path, info)
        _evict_audio_cache(protect=path)
        log.info(
            "Downloaded %s in %.1fs (%s)", track.title or track.url,
            time.monotonic() - started, os.path.basename(path),
        )
        return path


async def download_track_audio(track):
    """Download a track's audio off the event loop."""
    return await asyncio.to_thread(_yt_download_sync, track)


def _spawn_stream_proc(url: str) -> subprocess.Popen:
    """Spawn a yt-dlp process streaming audio to stdout (for first-play).

    Using the yt-dlp CLI (same version as the venv) means stdout is a
    plain pipe ffmpeg can consume, and stderr is sent to /dev/null --
    nobody reads it, so piping it would risk a full pipe buffer
    deadlocking the child. The Python API's outtmpl "-" would dump audio
    into this process's stdout instead. Audio starts on the first
    fragment, so the full file transfer no longer gates playback on a
    slow link.
    """
    return subprocess.Popen(
        [sys.executable, "-m", "yt_dlp",
         "--quiet", "--no-warnings", "--no-playlist",
         "-f", YDL_FORMAT,
         "--concurrent-fragments", "8",
         "--retries", "3", "--fragment-retries", "3",
         "--socket-timeout", "10", "--force-ipv4",
         "-o", "-", url],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
    )


async def _stream_still_running(proc: subprocess.Popen) -> bool:
    """True if `proc` is still running after STREAM_GRACE_SECONDS.

    Healthy extractions take 2-8s, so a process that exits inside the
    grace window has failed (dead video / bad format). Waiting here
    costs nothing for a healthy stream: ffmpeg is not started yet,
    and first audio is gated by yt-dlp's first fragment either way.
    """
    try:
        await asyncio.to_thread(proc.wait, STREAM_GRACE_SECONDS)
        return False  # exited (success or failure) -- fall back to download
    except subprocess.TimeoutExpired:
        return True
    except Exception:
        return proc.poll() is None


async def _try_stream_track(track):
    """Return a live yt-dlp pipe process for `track`, or None to use the file path.

    Only for titled tracks with a direct URL: untitled single links
    need a real download to learn their title, and Spotify tracks
    must be matched to a YouTube URL first. Prefetched files always
    win over streaming (they are already on disk).
    """
    if not track.url or not track.title or track.filepath:
        return None
    if track.dl_future is not None and not track.dl_future.done():
        # Prefetch is already downloading this one -- reuse it.
        return None
    if _cache_lookup(track):
        # Already downloaded -- the file path is faster than re-streaming.
        return None
    try:
        proc = _spawn_stream_proc(track.url)
    except Exception as exc:
        log.warning("Could not spawn stream for %s: %s", track.title, exc)
        return None
    track.stream_proc = proc
    if await _stream_still_running(proc):
        log.info("Streaming %s (first fragment gates playback)", track.title)
        return proc
    # Exited within the grace window: likely a dead video or format
    # error. Kill it and let the download path (with its title-search
    # fallback) handle it.
    _kill_stream_proc(track)
    return None


class GuildMusic:
    """Per-server music state: queue, current track, and where to post updates."""

    def __init__(self, guild):
        self.guild = guild
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.channel = None          # text channel for "now playing" messages
        self.lock = asyncio.Lock()   # guards queue mutations
        self.loading: bool = False   # true while matching/downloading the next track
        self.play_task: asyncio.Task | None = None    # background _play_next run
        self.prefetch_task: asyncio.Task | None = None
        self.prefetch_wake = asyncio.Event()  # set when new prefetch work arrives
        self.linger_task: asyncio.Task | None = None
        self.empty_task: asyncio.Task | None = None  # 'leave if channel is empty' timer
        self.no_linger: bool = False  # True when an explicit /stop demands leaving now
        self.loading_track: Track | None = None
        self.skip_loading: bool = False


def build_now_playing_embed(track):
    """Build the 'now playing' embed posted when a track starts."""
    if track.source == "Radio" and track.radio_station:
        st = track.radio_station
        link = st.homepage or track.url
        desc_parts = (
            [f"[\U0001f310 Station Website]({st.homepage})"]
            if st.homepage
            else ["\U0001f4fb Live internet radio stream"]
        )
        if st.subtitle:
            desc_parts.append(st.subtitle)
        embed = discord.Embed(
            title=track.title[:256],
            url=link,
            color=COLOR_MUSIC,
            description="\n".join(desc_parts),
        )
        embed.add_field(name="\U0001f3b5 Requested by", value=track.requester or "Unknown", inline=True)
        embed.add_field(name="\u23f1\ufe0f Duration", value="\U0001f534 Live", inline=True)
        embed.add_field(name="\U0001f50e Source", value="Live Radio", inline=True)
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        embed.set_footer(text="Radio \u00b7 streamed live via ffmpeg")
        return embed

    if track.source == "Spotify" and track.spotify_meta:
        description = (
            f"[\u25b6\ufe0f Watch on YouTube]({track.url}) \u00b7 "
            f"[\U0001f3a7 Open on Spotify]({track.spotify_meta.spotify_url})"
        )
    else:
        description = f"[\u25b6\ufe0f Watch on YouTube]({track.url})"
    embed = discord.Embed(
        title=track.title[:256],
        url=track.url,
        color=COLOR_MUSIC,
        description=description,
    )
    label = "Spotify link \u2192 YouTube match" if track.source == "Spotify" else track.source
    dur_label = "\U0001f534 Live" if track.is_stream else _fmt_duration(track.duration)
    embed.add_field(name="\U0001f3b5 Requested by", value=track.requester or "Unknown", inline=True)
    embed.add_field(name="\u23f1\ufe0f Duration", value=dur_label, inline=True)
    embed.add_field(name="\U0001f50e Source", value=label, inline=True)
    if track.thumbnail:
        embed.set_thumbnail(url=track.thumbnail)
    embed.set_footer(text="Music \u00b7 streamed via yt-dlp + ffmpeg")
    return embed


def build_radio_search_embed(query: str, stations: list[RadioStation], country: str | None = None):
    """Build an embed listing matching live radio stations."""
    lines = []
    for idx, st in enumerate(stations[:10], 1):
        name = f"[{st.name}]({st.homepage})" if st.homepage else f"**{st.name}**"
        meta = f"\n\u2003{st.subtitle}" if st.subtitle else ""
        lines.append(f"`{idx}.` {name}{meta}")
    title = f"\U0001f4fb Radio search: {query}"
    if country:
        title += f" ({country.strip()})"
    embed = discord.Embed(
        title=title[:256],
        color=COLOR_MUSIC,
        description="\n".join(lines)[:4000],
    )
    embed.set_footer(text="Select a station below to tune in \u00b7 powered by Radio Browser")
    return embed


class RadioPickerView(discord.ui.View):
    """Interactive dropdown menu for tuning into a radio station."""

    def __init__(
        self,
        stations: list[RadioStation],
        placeholder: str = "Pick a radio station to play...",
        timeout: float = 180.0,
    ):
        super().__init__(timeout=timeout)
        self.stations = stations[:10]
        options = [
            discord.SelectOption(
                label=f"{idx}. {st.name}"[:100],
                value=str(idx - 1),
                description=st.subtitle[:100] if st.subtitle else None,
            )
            for idx, st in enumerate(self.stations, 1)
        ]
        select = discord.ui.Select(
            placeholder=placeholder[:150],
            min_values=1,
            max_values=1,
            options=options,
        )
        select.callback = self._on_select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction):
        try:
            await interaction.response.defer()
            if interaction.guild is None:
                raise MusicError("Music commands only work inside a server.")
            idx = int(interaction.data["values"][0])
            station = self.stations[idx]
            status, track = await bot._enqueue_radio_station(interaction, station)
            if status == "failed":
                await interaction.followup.send(
                    f"\u26a0\ufe0f Couldn't connect to **{track.title}**.",
                    ephemeral=True,
                )
            elif status == "switched":
                await interaction.followup.send(
                    f"\U0001f4fb **{interaction.user.display_name}** switched to **{track.title}**."
                )
            elif status == "playing":
                await interaction.followup.send(
                    f"\U0001f4fb Tuned in to **{track.title}**."
                )
            else:
                await interaction.followup.send(
                    f"\U0001f4fb Queued **{track.title}** _(use `/skip` to tune in now)_."
                )
        except MusicError as exc:
            msg = f"\u26a0\ufe0f {exc}"
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception as exc:
            log.error("radio select failed: %s", exc, exc_info=True)
            msg = "\u26a0\ufe0f Something went wrong tuning in \u2014 check the bot's console."
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)

# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------
class EpicBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.announcement_task = None
        self.once_mode = False
        self.music_guilds = {}
        self.movie_votes = {}  # guild_id -> active MovieVote (in-memory)
        self.game_votes = {}   # guild_id -> active GameVote (in-memory)
        # Clean up partial / disposable leftovers from previous runs, but
        # keep the persistent audio cache (files keyed by video id) so
        # replays don't pay extraction again after a restart.
        try:
            if AUDIO_CACHE_DIR.exists():
                for leftover in AUDIO_CACHE_DIR.iterdir():
                    try:
                        if _is_cache_file(leftover) or leftover.name.endswith(".json"):
                            continue
                        leftover.unlink()
                    except OSError:
                        pass
        except OSError:
            pass

    async def _sync_commands(self, guilds=None):
        """Register slash commands with Discord for the given guilds.

        discord.py 2.7+ puts bare @tree.command() registrations in the global
        bucket, and sync(guild=...) only sends guild-scoped commands -- so a
        plain per-guild sync would silently register NOTHING (no error, empty
        result). Copy the global commands into each guild first, then sync:
        that registers them immediately (no global propagation delay).
        sync() returns the list Discord actually stored, so log the count.
        """
        targets = list(guilds) if guilds is not None else list(self.guilds)
        # Guilds are independent: sync them concurrently (copy_global_to is
        # synchronous and runs before each await, so no shared-state race).
        await asyncio.gather(*(self._sync_one(guild) for guild in targets))

    async def _sync_one(self, guild):
        try:
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("Synced %d commands for %s", len(synced), guild.name)
        except Exception as exc:
            log.warning("Failed to sync commands for %s: %s", guild.name, exc)

    async def on_ready(self):
        log.info("Logged in as %s (%s)", self.user, self.user.id)
        # Syncing commands and the initial free-game check are independent:
        # run them together so startup (and first announcement) is faster.
        # return_exceptions so one failing half cannot cancel the other.
        await asyncio.gather(self._sync_commands(), self._check_and_announce(),
                             return_exceptions=True)
        # In once-mode we're done -- shut the client down and let the process exit.
        if self.once_mode:
            log.info("Once-mode complete; closing the client.")
            await self.close()
            return
        # Otherwise, start the hourly free-game check. Don't spawn a second
        # loop on Discord reconnects.
        if self.announcement_task is None or self.announcement_task.done():
            self.announcement_task = asyncio.create_task(self._watch_loop())

    async def on_guild_join(self, guild):
        await self._sync_commands([guild])

    async def _watch_loop(self):
        while True:
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            try:
                await self._check_and_announce()
            except Exception as exc:
                log.error("Error during free-game check: %s", exc)

    def _can_send_to(self, guild, channel):
        """True if the bot has permission to send messages in this channel."""
        try:
            return bool(channel.permissions_for(guild.me).send_messages)
        except Exception:
            return False

    def _announcement_channel_for(self, guild):
        """Pick the channel to announce in: configured, else first sendable."""
        channel_id = config.get("channel_id")
        if channel_id:
            ch = guild.get_channel(channel_id)
            if ch and self._can_send_to(guild, ch):
                return ch
        for ch in guild.text_channels:
            if self._can_send_to(guild, ch):
                return ch
        return None

    async def _check_and_announce(self):
        """Fetch free games and announce if anything changed since last time."""
        try:
            current, upcoming = await get_free_games()
        except Exception as exc:
            log.error("Failed to fetch free games: %s", exc)
            return

        ids = [g["slug"] for g in current]
        if ids == config.get("last_announced"):
            log.debug("No change in free games; skipping announcement.")
            return

        # Nothing free right now -- just remember state to avoid re-posting.
        if not current:
            config["last_announced"] = ids
            save_config(config)
            return

        # Build the embeds once and reuse them across guilds (Discord
        # serializes them per send, so no per-guild rebuild is needed).
        embeds = [build_free_game_embed(g) for g in current]
        if upcoming and embeds:
            nxt = upcoming[0]
            try:
                embeds[0].add_field(
                    name="\u23f3 Next up",
                    value=f"{nxt['title']} \u00b7 {_format_window(nxt['start'], nxt['end'])}",
                    inline=False,
                )
            except Exception:
                pass
        # Sends to different guilds are independent: post concurrently.
        # return_exceptions=True so one guild's failure cannot abort the
        # other sends or the state save below.
        await asyncio.gather(
            *(self._announce_to(guild, embeds) for guild in self.guilds),
            return_exceptions=True,
        )
        config["last_announced"] = ids
        save_config(config)

    async def _announce_to(self, guild, embeds):
        channel = self._announcement_channel_for(guild)
        if not channel:
            return
        try:
            await channel.send(embeds=embeds)
            log.info("Announced free game(s) in %s (%s)", guild.name, channel.name)
        except Exception as exc:
            log.error("Failed to send announcement in %s: %s", guild.name, exc)

    # -- Music helpers -------------------------------------------------------
    def _guild_music(self, guild):
        """Get (or create) the per-guild music state."""
        gm = self.music_guilds.get(guild.id)
        if gm is None:
            gm = GuildMusic(guild)
            self.music_guilds[guild.id] = gm
        return gm

    async def _ensure_voice(self, interaction):
        """Make sure the user is in a voice channel and the bot may join it."""
        voice = interaction.user.voice
        if voice is None or voice.channel is None:
            raise MusicError("Join a voice channel first, then use /play.")
        channel = voice.channel
        perms = channel.permissions_for(interaction.guild.me)
        if not perms.connect:
            raise MusicError(
                "I can't connect to that voice channel \u2014 re-invite me with the "
                "updated permissions link in README.md (needs Connect + Speak)."
            )
        if not perms.speak:
            raise MusicError(
                "I can't speak in that voice channel \u2014 re-invite me with the "
                "updated permissions link in README.md (needs Connect + Speak)."
            )
        vc = interaction.guild.voice_client
        if vc is not None and not vc.is_connected():
            try:
                await vc.disconnect()
            except Exception:
                pass
            vc = None
        if vc is None:
            await channel.connect()
        elif vc.channel != channel:
            await vc.move_to(channel)
        if interaction.guild is not None:
            # Requester is in the channel, so this cancels any stale
            # empty-channel timer; it re-arms if they leave.
            self._schedule_empty_check(self._guild_music(interaction.guild))
        return channel

    async def _post(self, gm, content=None, embed=None):
        """Post a message to the guild's music channel, if we have one."""
        if gm.channel is None:
            return
        try:
            await gm.channel.send(content=content, embed=embed)
        except Exception as exc:
            log.debug("Could not post music update in %s: %s", gm.guild.name, exc)

    @staticmethod
    def _delete_track_file(track):
        """Remove a track's audio file, unless it is a persistent-cache file.

        Cache files are kept across plays and restarts so replays start
        instantly; only stray non-cache downloads are removed.
        """
        _kill_stream_proc(track)
        path = track.filepath
        if path and not _is_cache_file(path):
            try:
                os.remove(path)
            except OSError:
                pass

    @staticmethod
    def _purge_queue_files(gm):
        """Drop queued tracks' file references (keeping cache files on disk)."""
        for t in list(gm.queue):
            _kill_stream_proc(t)
            if t.filepath and not _is_cache_file(t.filepath):
                try:
                    os.remove(t.filepath)
                except OSError:
                    pass
            t.filepath = None

    async def _disconnect_voice(self, gm):
        """Disconnect from voice, if connected (best effort)."""
        vc = gm.guild.voice_client
        if vc is not None and vc.is_connected():
            try:
                await vc.disconnect()
            except Exception:
                pass

    # -- Fast start: prefetch + linger ---------------------------------------
    def _cancel_linger(self, gm):
        """Cancel a pending 'leave after idle' disconnect, if any."""
        if gm.linger_task is not None and not gm.linger_task.done():
            gm.linger_task.cancel()
        gm.linger_task = None

    def _schedule_prefetch(self, gm):
        """Make sure the prefetch worker is running and knows about new work."""
        if gm.prefetch_task is None or gm.prefetch_task.done():
            gm.prefetch_task = asyncio.create_task(self._prefetch_loop(gm))
        gm.prefetch_wake.set()

    def _schedule_linger_disconnect(self, gm):
        """Start (or restart) the idle timer that leaves the voice channel."""
        self._cancel_linger(gm)
        self._schedule_empty_check(gm)
        if VOICE_LINGER_SECONDS <= 0:
            gm.linger_task = asyncio.create_task(self._disconnect_voice(gm))
            return
        gm.linger_task = asyncio.create_task(self._linger_disconnect(gm))

    async def _linger_disconnect(self, gm):
        """Wait out the linger window, then leave if the queue is still empty."""
        try:
            await asyncio.sleep(VOICE_LINGER_SECONDS)
            async with gm.lock:
                if gm.queue or gm.current:
                    return  # something new arrived; stay connected
            await self._disconnect_voice(gm)
            log.info("Linger timeout in %s; left the voice channel.", gm.guild.name)
        except asyncio.CancelledError:
            pass
        finally:
            gm.linger_task = None

    def _channel_has_listeners(self, gm):
        """True if a non-bot member is in the bot's voice channel."""
        vc = gm.guild.voice_client
        if vc is None or not vc.is_connected() or getattr(vc, "channel", None) is None:
            return False
        for member in getattr(vc.channel, "members", None) or []:
            if getattr(member, "bot", False):
                continue
            if self.user is not None and getattr(member, "id", None) == self.user.id:
                continue
            return True
        return False

    def _cancel_empty_check(self, gm):
        """Cancel a pending 'leave if channel is empty' timer, if any."""
        if gm.empty_task is not None and not gm.empty_task.done():
            gm.empty_task.cancel()
        gm.empty_task = None

    def _schedule_empty_check(self, gm):
        """Arm the empty-channel leave timer if nobody is listening.

        Call whenever occupancy may have changed: on join, when a track
        starts, and on voice-state updates. A running timer is not reset
        by repeated calls, so the 5-minute clock only starts when the
        channel actually becomes empty and resets when someone rejoins.
        """
        vc = gm.guild.voice_client
        if vc is None or not vc.is_connected():
            self._cancel_empty_check(gm)
            return
        if self._channel_has_listeners(gm):
            self._cancel_empty_check(gm)
            return
        if gm.empty_task is not None and not gm.empty_task.done():
            return  # already counting; don't reset the clock
        gm.empty_task = asyncio.create_task(self._empty_channel_disconnect(gm))

    async def _empty_channel_disconnect(self, gm):
        """Wait out the empty window, then leave if still nobody is listening."""
        try:
            await asyncio.sleep(VOICE_EMPTY_SECONDS)
            if self._channel_has_listeners(gm):
                return  # someone came back during the window
            self._cancel_linger(gm)
            vc = None
            async with gm.lock:
                if self._channel_has_listeners(gm):
                    return
                vc = gm.guild.voice_client
                if vc is None or not vc.is_connected():
                    gm.queue.clear()
                    gm.current = None
                    return
                if gm.current:
                    self._delete_track_file(gm.current)
                self._purge_queue_files(gm)
                gm.queue.clear()
                gm.current = None
                gm.loading_track = None
                if gm.loading:
                    gm.skip_loading = True
                if vc.is_playing() or vc.is_paused():
                    # Let the after-callback run _play_next, which sees
                    # the empty queue and (with no_linger) disconnects.
                    gm.no_linger = True
                    vc.stop()
                else:
                    await self._disconnect_voice(gm)
            log.info("No listeners in %s for %ss; left the voice channel.",
                     gm.guild.name, VOICE_EMPTY_SECONDS)
        except asyncio.CancelledError:
            pass
        finally:
            gm.empty_task = None

    async def _prefetch_loop(self, gm):
        """Download upcoming tracks in the background while the current one plays.

        By the time a track reaches the front of the queue its audio is
        usually already on disk, so playback starts almost instantly.
        """
        loop = asyncio.get_running_loop()
        try:
            while True:
                gm.prefetch_wake.clear()
                track = None
                fut = None
                async with gm.lock:
                    # No voice-connection gate: prefetching while the bot is
                    # still connecting overlaps the download with the
                    # connect, so the first track can start the moment
                    # the voice channel is ready. Cache files make this
                    # cheap even for long playlists.
                    pending = [
                        t for t in gm.queue
                        if not t.is_stream and not t.filepath and not t.dl_failed and t.dl_future is None
                    ]
                    # Cap how far ahead we download: count tracks already
                    # on disk but not played yet. Comparing against the
                    # whole undownloaded backlog instead would never fire
                    # for playlists longer than MAX_PREFETCH_AHEAD.
                    downloaded_ahead = sum(1 for t in gm.queue if t.filepath)
                    if pending and downloaded_ahead + 1 <= MAX_PREFETCH_AHEAD:
                        track = pending[0]
                        fut = loop.create_future()
                        track.dl_future = fut
                if track is None or fut is None:
                    await gm.prefetch_wake.wait()
                    continue
                try:
                    if not track.url and track.spotify_meta is not None:
                        yt_url, yt_dur, _ = await _match_spotify_track_on_youtube(track.spotify_meta)
                        track.url = yt_url
                        if not track.duration and yt_dur:
                            track.duration = yt_dur
                    track.filepath = await download_track_audio(track)
                except Exception as exc:
                    track.dl_failed = True
                    log.warning("Prefetch failed for %s: %s", track.title or track.url, exc)
                finally:
                    track.dl_future = None
                    if not fut.done():
                        fut.set_result(None)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.error("Prefetch worker crashed in %s: %s", gm.guild.name, exc)
        finally:
            gm.prefetch_task = None
            # Release anyone waiting on an in-flight download we won't finish.
            for t in list(gm.queue):
                f = t.dl_future
                if f is not None and not f.done():
                    f.set_result(None)

    async def _ensure_track_audio(self, gm, track):
        """Return a local audio path for a track, downloading if needed.

        If the prefetch worker is already downloading this track, wait for
        that download instead of starting a second one.
        """
        if track.filepath and os.path.exists(track.filepath):
            return track.filepath
        fut = track.dl_future
        if fut is not None and not fut.done():
            await fut  # prefetch in flight -- reuse its result
            if track.filepath and os.path.exists(track.filepath):
                return track.filepath
            track.dl_failed = True
            raise MusicError(f"Couldn't download the audio for **{track.title or track.url}**.")
        if track.dl_failed:
            raise MusicError(f"Couldn't download the audio for **{track.title or track.url}**.")
        # Nothing in flight: resolve (Spotify -> YouTube) and download now.
        if not track.url and track.spotify_meta is not None:
            yt_url, yt_dur, _ = await _match_spotify_track_on_youtube(track.spotify_meta)
            track.url = yt_url
            if not track.duration and yt_dur:
                track.duration = yt_dur
        try:
            path = await download_track_audio(track)
            track.filepath = path
            return path
        except MusicError:
            raise
        except Exception as exc:
            track.dl_failed = True
            raise MusicError(
                f"Couldn't download the audio for **{track.title or track.url}**: {exc}"
            ) from exc

    def _after_cb(self, gm):
        """Callback fired by discord.py (from the audio thread) when playback ends."""
        def after(error):
            if error:
                log.error("Playback error in %s: %s", gm.guild.name, error)
            asyncio.run_coroutine_threadsafe(self._on_playback_end(gm), self.loop)
        return after

    async def _on_playback_end(self, gm):
        """Current track finished (or was skipped): play the next one or leave."""
        async with gm.lock:
            if gm.current:
                self._delete_track_file(gm.current)
            gm.current = None
            if gm.loading:
                return
            gm.loading = True
        await self._play_next(gm)

    async def _play_next(self, gm):
        """Pop the queue and start playback; leave the channel when it's empty."""
        try:
            while True:
                async with gm.lock:
                    vc = gm.guild.voice_client
                    if vc is None or not vc.is_connected():
                        if gm.queue or gm.current:
                            log.info("Voice connection gone in %s; dropping queue.", gm.guild.name)
                        if gm.current:
                            self._delete_track_file(gm.current)
                        self._purge_queue_files(gm)
                        gm.queue.clear()
                        gm.current = None
                        return
                    if not gm.queue:
                        break
                    track = gm.queue.popleft()
                    gm.prefetch_wake.set()  # room for the worker to prefetch the next one
                    gm.loading_track = track
                    gm.skip_loading = False

                if track.is_stream:
                    async with gm.lock:
                        if gm.skip_loading:
                            gm.skip_loading = False
                            gm.loading_track = None
                            continue
                        vc = gm.guild.voice_client
                        if vc is None or not vc.is_connected():
                            gm.queue.clear()
                            gm.current = None
                            gm.loading_track = None
                            return
                        gm.current = track
                        self._cancel_linger(gm)
                        self._schedule_empty_check(gm)
                        gm.loading_track = None
                        audio = None
                        try:
                            audio = BufferedStreamAudio(
                                track.url,
                                executable=FFMPEG_PATH or "ffmpeg",
                                before_options=FFMPEG_STREAM_BEFORE_OPTS,
                            )
                            vc.play(
                                audio, after=self._after_cb(gm),
                                bitrate=192, fec=True, expected_packet_loss=0.1,
                                application="audio", signal_type="music",
                            )
                        except Exception as exc:
                            log.error(
                                "Failed to start radio stream %s in %s: %s",
                                track.title,
                                gm.guild.name,
                                exc,
                            )
                            if audio is not None:
                                try:
                                    audio.cleanup()
                                except Exception:
                                    pass
                            gm.current = None
                            started = False
                        else:
                            started = True

                    if not started:
                        await self._post(
                            gm,
                            content=f"\u26a0\ufe0f Couldn't connect to **{track.title}** \u2014 skipping.",
                        )
                        continue
                    await self._post(gm, embed=build_now_playing_embed(track))
                    return

                if not track.url and track.spotify_meta is not None:
                    try:
                        yt_url, yt_dur, _ = await _match_spotify_track_on_youtube(track.spotify_meta)
                        track.url = yt_url
                        if not track.duration and yt_dur:
                            track.duration = yt_dur
                    except MusicError as exc:
                        log.warning("Skipping %s: %s", track.title, exc)
                        await self._post(gm, content=f"\u26a0\ufe0f {exc}")
                        async with gm.lock:
                            gm.loading_track = None
                            gm.skip_loading = False
                        continue
                    except Exception as exc:
                        log.error("Failed to match %s: %s", track.title, exc)
                        await self._post(
                            gm,
                            content=f"\u26a0\ufe0f Couldn't find **{track.title}** on YouTube \u2014 skipping.",
                        )
                        async with gm.lock:
                            gm.loading_track = None
                            gm.skip_loading = False
                        continue

                async with gm.lock:
                    if gm.skip_loading:
                        gm.skip_loading = False
                        gm.loading_track = None
                        continue

                play_started_at = time.monotonic()

                # First-play fast path: stream audio from yt-dlp so the
                # first fragment (not the full download) gates playback.
                # Prefetched / cached tracks skip this and use the file.
                stream_proc = await _try_stream_track(track) if not track.filepath else None
                if stream_proc is not None:
                    async with gm.lock:
                        if gm.skip_loading:
                            _kill_stream_proc(track)
                            gm.skip_loading = False
                            gm.loading_track = None
                            continue
                        vc = gm.guild.voice_client
                        if vc is None or not vc.is_connected():
                            _kill_stream_proc(track)
                            self._purge_queue_files(gm)
                            gm.queue.clear()
                            gm.current = None
                            gm.loading_track = None
                            return
                        gm.current = track
                        self._cancel_linger(gm)
                        self._schedule_empty_check(gm)
                        gm.loading_track = None
                        try:
                            audio = discord.FFmpegPCMAudio(
                                stream_proc.stdout,
                                executable=FFMPEG_PATH or "ffmpeg",
                                pipe=True,
                                before_options="-vn -loglevel error",
                            )
                            vc.play(audio, after=self._after_cb(gm))
                        except Exception as exc:
                            log.error("Failed to start stream playback in %s: %s", gm.guild.name, exc)
                            _kill_stream_proc(track)
                            gm.current = None
                            started = False
                        else:
                            started = True
                    if not started:
                        await self._post(gm, content="\u26a0\ufe0f Couldn't start playback for that track.")
                        continue
                    log.info("Playing %s (stream, %.1fs to vc.play)", track.title, time.monotonic() - play_started_at)
                    await self._post(gm, embed=build_now_playing_embed(track))
                    return

                # Audio is usually already on disk thanks to the prefetch
                # worker, so this returns almost instantly for queued tracks.
                try:
                    track.filepath = await self._ensure_track_audio(gm, track)
                except MusicError as exc:
                    log.warning("Skipping %s: %s", track.title or track.url, exc)
                    await self._post(gm, content=f"\u26a0\ufe0f {exc}")
                    async with gm.lock:
                        gm.loading_track = None
                        gm.skip_loading = False
                    continue
                except Exception as exc:
                    log.error("Failed to prepare %s: %s", track.title or track.url, exc)
                    await self._post(
                        gm, content="\u26a0\ufe0f Something went wrong loading that track \u2014 skipping."
                    )
                    async with gm.lock:
                        gm.loading_track = None
                        gm.skip_loading = False
                    continue

                async with gm.lock:
                    if gm.skip_loading:
                        self._delete_track_file(track)
                        gm.skip_loading = False
                        gm.loading_track = None
                        continue
                    vc = gm.guild.voice_client
                    if vc is None or not vc.is_connected():
                        self._delete_track_file(track)
                        self._purge_queue_files(gm)
                        gm.queue.clear()
                        gm.current = None
                        gm.loading_track = None
                        return
                    gm.current = track
                    self._cancel_linger(gm)
                    self._schedule_empty_check(gm)
                    gm.loading_track = None
                    try:
                        audio = discord.FFmpegPCMAudio(track.filepath, executable=FFMPEG_PATH or "ffmpeg")
                        vc.play(audio, after=self._after_cb(gm))
                    except Exception as exc:
                        log.error("Failed to start playback in %s: %s", gm.guild.name, exc)
                        self._delete_track_file(track)
                        gm.current = None
                        started = False
                    else:
                        started = True

                if not started:
                    await self._post(gm, content="\u26a0\ufe0f Couldn't start playback for that track.")
                    continue
                log.info("Playing %s (file, %.1fs to vc.play)", track.title, time.monotonic() - play_started_at)
                await self._post(gm, embed=build_now_playing_embed(track))
                return

            # Queue empty -- leave right away on an explicit /stop, otherwise
            # linger in case someone queues something new.
            if gm.no_linger:
                gm.no_linger = False
                await self._disconnect_voice(gm)
            else:
                if VOICE_LINGER_SECONDS > 0:
                    mins = VOICE_LINGER_SECONDS / 60
                    when = f"{mins:.0f} minutes" if mins >= 1 else f"{VOICE_LINGER_SECONDS} seconds"
                    await self._post(
                        gm,
                        content=(
                            f"\u2705 Queue finished \u2014 I'll hang out for {when} in case "
                            f"you want to add more, then leave. Use /play to queue a song."
                        ),
                    )
                self._schedule_linger_disconnect(gm)
        finally:
            async with gm.lock:
                gm.loading = False
                gm.loading_track = None
                gm.skip_loading = False

    async def _enqueue_radio_station(self, interaction, station: RadioStation):
        """Join voice and tune into (or queue) a live radio station."""
        guild = interaction.guild
        if guild is None:
            raise MusicError("Music commands only work inside a server.")
        gm = self._guild_music(guild)
        await self._ensure_voice(interaction)
        track = Track(
            url=station.stream_url,
            title=station.name,
            source="Radio",
            duration=None,
            requester=interaction.user.display_name,
            thumbnail=station.favicon,
            is_stream=True,
            radio_station=station,
        )
        idle = False
        async with gm.lock:
            gm.channel = interaction.channel
            vc = guild.voice_client
            playing = vc is not None and (vc.is_playing() or vc.is_paused())
            switching_radio = bool(playing and gm.current and gm.current.is_stream)
            switching_loading_radio = bool(
                gm.loading and gm.loading_track and gm.loading_track.is_stream
            )
            idle = not playing and not gm.loading
            if switching_radio:
                gm.queue.appendleft(track)
                vc.stop()
                status = "switched"
            elif switching_loading_radio:
                gm.queue.appendleft(track)
                gm.skip_loading = True
                status = "switched"
            else:
                gm.queue.append(track)
                if idle:
                    gm.loading = True
                    status = "playing"
                else:
                    status = "queued"
        if idle:
            await self._play_next(gm)
            if gm.current is None:
                return "failed", track
        return status, track

    async def _stop_music(self, gm):
        """Stop playback, clear the queue, and leave the voice channel."""
        self._cancel_linger(gm)
        self._cancel_empty_check(gm)
        async with gm.lock:
            if gm.current:
                self._delete_track_file(gm.current)
            self._purge_queue_files(gm)
            gm.queue.clear()
            gm.current = None
            gm.loading_track = None
            if gm.loading:
                gm.skip_loading = True
            vc = gm.guild.voice_client
        if vc is None:
            return
        if vc.is_playing() or vc.is_paused():
            gm.no_linger = True  # /stop means leave now, don't linger
            vc.stop()  # the after-callback sees the empty queue and disconnects
        elif vc.is_connected():
            await self._disconnect_voice(gm)

    # -- Movie night ---------------------------------------------------------
    def _active_vote(self, guild):
        """The guild's active movie vote, if any."""
        return self.movie_votes.get(guild.id)

    async def _start_vote(self, interaction, genre, hours):
        """Fetch TMDb candidates, post the vote message, arm the end timer."""
        guild = interaction.guild
        if guild is None:
            raise MovieError("Movie night commands only work inside a server.")
        if self._active_vote(guild) is not None:
            raise MovieError(
                "A movie vote is already running in this server — check it with "
                "/movienight or stop it with /movienight cancel."
            )
        if not TMDB_API_KEY:
            raise MovieError(
                "Movie night needs a free TMDb API key: register at "
                "https://www.themoviedb.org/settings/api, "
                "put your key in the bot's .env file as TMDB_API_KEY and restart the bot."
            )
        await interaction.response.defer()
        try:
            candidates = await fetch_candidates(TMDB_API_KEY, genre)
        except MovieError:
            raise
        except Exception as exc:
            log.error("TMDb fetch failed: %s", exc, exc_info=True)
            raise MovieError(
                "Couldn't reach TMDb right now — try again in a bit."
            ) from exc

        now = datetime.now().astimezone()
        end_time = now + timedelta(hours=hours or DEFAULT_VOTE_HOURS)
        vote = MovieVote(
            guild_id=guild.id,
            channel_id=interaction.channel.id,
            started_by=interaction.user.id,
            started_by_name=interaction.user.display_name,
            genre=genre,
            candidates=candidates,
            end_time=end_time,
        )
        view = VoteView(self, vote)
        vote.view = view
        vote.message = await interaction.channel.send(
            embed=build_vote_embed(vote), view=view)
        self.movie_votes[guild.id] = vote
        vote.end_task = asyncio.create_task(self._vote_end_timer(vote))
        await interaction.followup.send(
            f"\U0001f3ac Vote posted — ends {_ts(end_time)} "
            f"(<t:{int(end_time.timestamp())}:R>).",
            ephemeral=True,
        )

    async def _vote_end_timer(self, vote):
        """Sleep until the vote's end time, then close it."""
        try:
            delay = (vote.end_time - datetime.now().astimezone()).total_seconds()
            if delay > 0:
                await asyncio.sleep(delay)
            await self._end_vote(vote)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.error("Vote end timer failed (guild %s): %s", vote.guild_id, exc)

    async def _end_vote(self, vote, cancelled_by=None):
        """Close a vote: disable the buttons, then announce the winner."""
        if self.movie_votes.get(vote.guild_id) is not vote:
            return  # already ended or replaced
        self.movie_votes.pop(vote.guild_id, None)
        if vote.end_task is not None and not vote.end_task.done():
            try:
                if vote.end_task is not asyncio.current_task():
                    vote.end_task.cancel()  # don't cancel ourselves mid-announce
            except RuntimeError:
                vote.end_task.cancel()
        vote.end_task = None

        # Grey out the vote buttons so late clicks can't reopen anything.
        if vote.view is not None:
            for child in vote.view.children:
                child.disabled = True
            try:
                await vote.message.edit(view=vote.view)
            except Exception:
                pass

        guild = self.get_guild(vote.guild_id)
        channel = guild.get_channel(vote.channel_id) if guild else None
        if channel is None:
            return

        if cancelled_by:
            await channel.send(
                f"\u274c Movie vote cancelled by {cancelled_by} — "
                "start a new one with /movienight start.")
            return

        winner_idx = compute_winner(vote)
        if winner_idx is None:
            await channel.send(
                "\U0001f3ac Movie vote finished with no votes — no movie chosen. "
                "Try /movienight start again, maybe with a genre.")
            return

        winner = vote.candidates[winner_idx]
        extras = {"runtime": None, "poster": None, "trailer": None}
        if TMDB_API_KEY:
            extras.update(await fetch_extras(TMDB_API_KEY, winner))
        await channel.send(
            embed=build_winner_embed(vote, winner, extras),
            view=WinnerView(self, vote, winner, extras),
        )
        log.info("Movie vote won by '%s' in guild %s (%d votes)",
                 winner.title, vote.guild_id, vote.total_votes())

    # -- Game night ----------------------------------------------------------
    def _active_game_vote(self, guild):
        """The guild's active game vote, if any."""
        return self.game_votes.get(guild.id)

    async def _start_game_vote(self, interaction, mode, genre, hours):
        """Fetch RAWG/browser candidates, post the vote, arm the end timer."""
        guild = interaction.guild
        if guild is None:
            raise GameError("Game night commands only work inside a server.")
        if self._active_game_vote(guild) is not None:
            raise GameError(
                "A game vote is already running in this server — check it "
                "with /gamenight or stop it with /gamenight cancel."
            )
        if mode not in GAME_MODES:
            raise GameError(f"Unknown mode '{mode}'.")
        if mode != "browser" and not RAWG_API_KEY:
            raise GameError(
                f"{GAME_MODES[mode][0]} mode needs a free RAWG API key: "
                "register at https://rawg.io/apidocs, add it to the bot's "
                ".env file as RAWG_API_KEY and restart the bot. (Browser "
                "mode works without any key.)"
            )
        await interaction.response.defer()
        try:
            candidates = await fetch_game_candidates(RAWG_API_KEY, mode, genre)
        except GameError:
            raise
        except Exception as exc:
            log.error("RAWG fetch failed: %s", exc, exc_info=True)
            raise GameError(
                "Couldn't reach RAWG right now — try again in a bit."
            ) from exc

        now = datetime.now().astimezone()
        end_time = now + timedelta(hours=hours or DEFAULT_VOTE_HOURS)
        vote = GameVote(
            guild_id=guild.id,
            channel_id=interaction.channel.id,
            started_by=interaction.user.id,
            started_by_name=interaction.user.display_name,
            mode=mode,
            genre=genre,
            candidates=candidates,
            end_time=end_time,
        )
        view = GameVoteView(self, vote)
        vote.view = view
        vote.message = await interaction.channel.send(
            embed=build_game_vote_embed(vote), view=view)
        self.game_votes[guild.id] = vote
        vote.end_task = asyncio.create_task(self._game_vote_end_timer(vote))
        await interaction.followup.send(
            f"\U0001f3ae Vote posted — ends {_ts(end_time)} "
            f"(<t:{int(end_time.timestamp())}:R>).",
            ephemeral=True,
        )

    async def _game_vote_end_timer(self, vote):
        """Sleep until the vote's end time, then close it."""
        try:
            delay = (vote.end_time - datetime.now().astimezone()).total_seconds()
            if delay > 0:
                await asyncio.sleep(delay)
            await self._end_game_vote(vote)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.error("Game vote end timer failed (guild %s): %s",
                      vote.guild_id, exc)

    async def _end_game_vote(self, vote, cancelled_by=None):
        """Close a game vote: disable the buttons, then announce the winner."""
        if self.game_votes.get(vote.guild_id) is not vote:
            return  # already ended or replaced
        self.game_votes.pop(vote.guild_id, None)
        if vote.end_task is not None and not vote.end_task.done():
            try:
                if vote.end_task is not asyncio.current_task():
                    vote.end_task.cancel()  # don't cancel ourselves mid-announce
            except RuntimeError:
                vote.end_task.cancel()
        vote.end_task = None

        # Grey out the vote buttons so late clicks can't reopen anything.
        if vote.view is not None:
            for child in vote.view.children:
                child.disabled = True
            try:
                await vote.message.edit(view=vote.view)
            except Exception:
                pass

        guild = self.get_guild(vote.guild_id)
        channel = guild.get_channel(vote.channel_id) if guild else None
        if channel is None:
            return

        if cancelled_by:
            await channel.send(
                f"\u274c Game vote cancelled by {cancelled_by} — "
                "start a new one with /gamenight start.")
            return

        winner_idx = compute_game_winner(vote)
        if winner_idx is None:
            await channel.send(
                "\U0001f3ae Game vote finished with no votes — no game "
                "chosen. Try /gamenight start again, maybe another mode.")
            return

        winner = vote.candidates[winner_idx]
        extras = {"description": None, "screenshots": [], "website": None}
        if RAWG_API_KEY and not winner.browser:
            extras.update(await fetch_game_extras(RAWG_API_KEY, winner))
        await channel.send(
            embed=build_game_winner_embed(vote, winner, extras),
            view=GameWinnerView(self, vote, winner, extras),
        )
        log.info("Game vote won by '%s' in guild %s (%d votes)",
                 winner.name, vote.guild_id, vote.total_votes())

    async def on_voice_state_update(self, member, before, after):
        """Clean up music state if the bot itself gets disconnected from voice."""
        if self.user is None or member.id != self.user.id:
            # Someone joined/left/moved: re-evaluate whether the bot's
            # channel still has listeners (starts the empty timer if not).
            if member.guild is not None:
                gm = self.music_guilds.get(member.guild.id)
                if gm is not None:
                    self._schedule_empty_check(gm)
            return
        guild = member.guild
        gm = self.music_guilds.get(guild.id) if guild else None
        if gm and after.channel is not None:
            self._schedule_empty_check(gm)  # bot moved: check the new channel
        if gm and after.channel is None:
            self._cancel_empty_check(gm)
            self._cancel_linger(gm)
            if gm.prefetch_task is not None and not gm.prefetch_task.done():
                gm.prefetch_task.cancel()
            if gm.current:
                self._delete_track_file(gm.current)
            self._purge_queue_files(gm)
            gm.queue.clear()
            gm.current = None
            log.info("Bot was disconnected from voice in %s; music state cleared.", guild.name)

    async def close(self):
        if self.announcement_task:
            self.announcement_task.cancel()
        for vote in list(self.movie_votes.values()):
            if vote.end_task is not None and not vote.end_task.done():
                vote.end_task.cancel()
        for vote in list(self.game_votes.values()):
            if vote.end_task is not None and not vote.end_task.done():
                vote.end_task.cancel()
        for gm in list(self.music_guilds.values()):
            self._cancel_linger(gm)
            self._cancel_empty_check(gm)
            for task in (gm.prefetch_task, gm.play_task):
                if task is not None and not task.done():
                    task.cancel()
            vc = gm.guild.voice_client
            if vc is not None and vc.is_connected():
                try:
                    await vc.disconnect()
                except Exception:
                    pass
        await super().close()


bot = EpicBot()

# ---------------------------------------------------------------------------
# Slash commands
# ---------------------------------------------------------------------------
@bot.tree.command(name="free", description="Show the current free game(s) on the Epic Games Store.")
async def cmd_free(interaction):
    # Defer first: a cold fetch can outlast Discord's 3s ack window.
    await interaction.response.defer()
    try:
        current, upcoming = await get_free_games()
    except Exception:
        await interaction.followup.send(
            "Couldn't reach the Epic Games Store right now. Try again in a bit.",
            ephemeral=True,
        )
        return
    if not current and not upcoming:
        await interaction.followup.send("No free games found right now.", ephemeral=True)
        return
    embeds = [build_free_game_embed(g) for g in current]
    embeds += [build_free_game_embed(g, is_upcoming=True) for g in upcoming]
    await interaction.followup.send(embeds=embeds)


@bot.tree.command(name="next", description="Show the upcoming free game(s) on the Epic Games Store.")
async def cmd_next(interaction):
    await interaction.response.defer()
    try:
        _, upcoming = await get_free_games()
    except Exception:
        await interaction.followup.send(
            "Couldn't reach the Epic Games Store right now. Try again in a bit.",
            ephemeral=True,
        )
        return
    if not upcoming:
        await interaction.followup.send("No upcoming free games found right now.", ephemeral=True)
        return
    embeds = [build_free_game_embed(g, is_upcoming=True) for g in upcoming]
    await interaction.followup.send(embeds=embeds)


@bot.tree.command(name="set_channel", description="Set the channel where free game announcements are posted (admin only).")
async def cmd_set_channel(interaction, channel: discord.TextChannel):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "Set the announcement channel inside a server.", ephemeral=True)
        return
    user = interaction.user
    is_admin = guild.owner == user or user.guild_permissions.manage_guild
    if not is_admin:
        await interaction.response.send_message(
            "You need **Manage Server** permission to change the announcement channel.",
            ephemeral=True,
        )
        return
    config["channel_id"] = channel.id
    save_config(config)
    await interaction.response.send_message(
        f"Free game announcements will now be posted in **{channel.name}**.",
        ephemeral=True,
    )


# ---------------------------------------------------------------------------
# Torrent search slash command
# ---------------------------------------------------------------------------
@bot.tree.command(
    name="torrent",
    description="Find safe magnet links to download a game (TPB + repack sites).",
)
@app_commands.describe(query="The game to search for (e.g. hollow knight)")
async def cmd_torrent(interaction, query: str):
    try:
        await interaction.response.defer(ephemeral=True)
        hits = await fetch_torrents(query)
    except TorrentError as exc:
        message = f"\u26a0\ufe0f {exc}"
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
        return
    except Exception as exc:
        log.error("torrent command failed: %s", exc, exc_info=True)
        message = ("\u26a0\ufe0f Something went wrong — check the bot's "
                   "console for details.")
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
        return
    # Only the requester sees the results (ephemeral).
    await interaction.followup.send(
        embeds=[build_torrent_embed(h) for h in hits], ephemeral=True)


# ---------------------------------------------------------------------------
# Music slash commands
# ---------------------------------------------------------------------------
@bot.tree.command(name="play", description="Play music by song name, YouTube link/playlist, or Spotify link.")
@app_commands.describe(query="A song name (e.g. drake headlines), YouTube link/playlist, or Spotify link")
async def cmd_play(interaction, query: str):
    gm = None
    idle = False  # set inside the lock below; reset on failure so it can't stick
    try:
        if interaction.guild is None:
            raise MusicError("Music commands only work inside a server.")
        guild = interaction.guild
        gm = bot._guild_music(guild)
        await interaction.response.defer()
        # Cancel any pending "leave after idle" first, so the bot can't
        # disconnect while a request is still being processed.
        bot._cancel_linger(gm)
        # Connect to voice and resolve the query in parallel: both take
        # ~1-2s of network time, and previously they ran back to back.
        # The prefetch worker then starts downloading as soon as the
        # queue is filled, overlapping with the followup below.
        voice_task = asyncio.create_task(bot._ensure_voice(interaction))
        resolve_task = asyncio.create_task(
            resolve_track(query, interaction.user.display_name)
        )
        voice_res, resolve_res = await asyncio.gather(
            voice_task, resolve_task, return_exceptions=True
        )
        if isinstance(voice_res, BaseException):
            raise voice_res
        if isinstance(resolve_res, BaseException):
            raise resolve_res
        tracks, note = resolve_res
        async with gm.lock:
            gm.channel = interaction.channel
            gm.queue.extend(tracks)
            vc = guild.voice_client
            idle = (vc is None or not (vc.is_playing() or vc.is_paused())) and not gm.loading
            if idle:
                gm.loading = True
        # Start downloading upcoming tracks in the background right away.
        bot._schedule_prefetch(gm)
        # Acknowledge immediately; playback (and any failure) is reported by
        # the player itself via the music channel.
        first = tracks[0]
        if len(tracks) == 1:
            title = first.title or first.url or "your link"
            verb = "Playing" if idle else "Queued"
            extra = " _(Spotify link \u2192 YouTube match)_" if first.source == "Spotify" else ""
            if not idle and gm.current and gm.current.is_stream:
                extra += " _(live radio is playing \u2014 use /skip to switch now)_"
            dur = f" \u00b7 {_fmt_duration(first.duration)}" if first.duration else ""
            await interaction.followup.send(f"\u25b6\ufe0f {verb}: **{title}**{extra}{dur}")
        else:
            suffix = note or ""
            if first.source == "Spotify":
                await interaction.followup.send(
                    f"\u2795 Queued **{len(tracks)}** tracks{suffix}"
                )
            else:
                await interaction.followup.send(
                    f"\u2795 Queued **{len(tracks)}** tracks from that playlist{suffix}"
                )
        if idle:
            gm.play_task = asyncio.create_task(bot._play_next(gm))
    except MusicError as exc:
        message = f"\u26a0\ufe0f {exc}"
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
        if gm is not None:
            if idle:
                gm.loading = False  # no _play_next was started; don't wedge
            # Keep the idle-leave timer running if we're still sitting in voice.
            bot._schedule_linger_disconnect(gm)
    except Exception as exc:
        log.error("play command failed: %s", exc, exc_info=True)
        message = "\u26a0\ufe0f Something went wrong — check the bot's console for details."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
        if gm is not None:
            if idle:
                gm.loading = False  # no _play_next was started; don't wedge
            bot._schedule_linger_disconnect(gm)


@bot.tree.command(name="radio", description="Search for a live radio station and play it in your voice channel.")
@app_commands.describe(
    query="Station name or genre (e.g. bbc radio 1, lofi, jazz)",
    country="Optional country name or 2-letter code (e.g. UK, US, DE)",
)
async def cmd_radio(interaction, query: str, country: str | None = None):
    try:
        if interaction.guild is None:
            raise MusicError("Music commands only work inside a server.")
        await interaction.response.defer()
        await bot._ensure_voice(interaction)
        stations = await search_radio_stations(query, USER_AGENT, country=country, limit=6)
        if not stations:
            raise MusicError(f"No live radio stations found for '{query}'.")
        status, track = await bot._enqueue_radio_station(interaction, stations[0])
        if status == "failed":
            await interaction.followup.send(
                f"\u26a0\ufe0f Couldn't connect to **{track.title}**.",
                ephemeral=True,
            )
            return
        if status == "switched":
            msg = f"\U0001f4fb Switched to **{track.title}**."
        elif status == "playing":
            msg = f"\U0001f4fb Tuned in to **{track.title}**."
        else:
            msg = f"\U0001f4fb Queued **{track.title}** _(use `/skip` to tune in now)_."
        if len(stations) > 1:
            view = RadioPickerView(
                stations,
                placeholder="Switch to another matching station...",
            )
            await interaction.followup.send(msg, view=view)
        else:
            await interaction.followup.send(msg)
    except (MusicError, RadioError) as exc:
        message = f"\u26a0\ufe0f {exc}"
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except Exception as exc:
        log.error("radio command failed: %s", exc, exc_info=True)
        message = "\u26a0\ufe0f Something went wrong \u2014 check the bot's console for details."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


@bot.tree.command(name="radio_search", description="Search live radio stations and pick one from a menu to play.")
@app_commands.describe(
    query="Station name or genre (e.g. lofi, rock, bbc, jazz)",
    country="Optional country name or 2-letter code (e.g. UK, US, DE)",
)
async def cmd_radio_search(interaction, query: str, country: str | None = None):
    try:
        await interaction.response.defer()
        stations = await search_radio_stations(query, USER_AGENT, country=country, limit=10)
        if not stations:
            await interaction.followup.send(
                f"\u26a0\ufe0f No live radio stations found for '{query}'.",
                ephemeral=True,
            )
            return
        embed = build_radio_search_embed(query, stations, country=country)
        view = RadioPickerView(stations)
        await interaction.followup.send(embed=embed, view=view)
    except RadioError as exc:
        message = f"\u26a0\ufe0f {exc}"
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except Exception as exc:
        log.error("radio_search command failed: %s", exc, exc_info=True)
        message = "\u26a0\ufe0f Something went wrong \u2014 check the bot's console for details."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


@bot.tree.command(name="pause", description="Pause the current track.")
async def cmd_pause(interaction):
    vc = interaction.guild.voice_client if interaction.guild else None
    if vc is None or not vc.is_playing():
        await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)
        return
    vc.pause()
    await interaction.response.send_message("\u23f8 Paused. Use /resume to continue.")


@bot.tree.command(name="resume", description="Resume the paused track.")
async def cmd_resume(interaction):
    vc = interaction.guild.voice_client if interaction.guild else None
    if vc is None or not vc.is_paused():
        await interaction.response.send_message("Nothing is paused right now.", ephemeral=True)
        return
    vc.resume()
    await interaction.response.send_message("\u25b6\ufe0f Resumed.")


@bot.tree.command(name="skip", description="Skip the current track (anyone can skip at any time).")
async def cmd_skip(interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "Music commands only work inside a server.", ephemeral=True
        )
        return
    gm = bot._guild_music(guild)
    skipped = None
    async with gm.lock:
        vc = guild.voice_client
        if vc is not None and (vc.is_playing() or vc.is_paused()):
            skipped = gm.current.title if gm.current else "the current track"
            vc.stop()  # the after-callback plays the next track or leaves
        elif gm.loading and gm.loading_track is not None:
            skipped = gm.loading_track.title
            gm.skip_loading = True
        elif gm.queue:
            skipped = gm.queue.popleft().title
    if skipped is None:
        await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)
        return
    await interaction.response.send_message(
        f"\u23ed\ufe0f **{interaction.user.display_name}** skipped **{skipped}**."
    )


@bot.tree.command(name="stop", description="Stop playback, clear the queue, and leave the voice channel.")
async def cmd_stop(interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("Music commands only work inside a server.", ephemeral=True)
        return
    gm = bot._guild_music(guild)
    vc = guild.voice_client
    playing = vc is not None and (vc.is_playing() or vc.is_paused())
    connected = vc is not None and vc.is_connected()
    if not playing and not gm.queue and not connected:
        await interaction.response.send_message("I'm not playing anything right now.", ephemeral=True)
        return
    await bot._stop_music(gm)
    await interaction.response.send_message(
        "\u23f9 Stopped \u2014 queue cleared and I left the voice channel."
    )


@bot.tree.command(name="queue", description="Show what's playing and what's up next.")
async def cmd_queue(interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("Music commands only work inside a server.", ephemeral=True)
        return
    gm = bot._guild_music(guild)
    lines = []
    if gm.current:
        t = gm.current
        link = (
            (t.radio_station.homepage if t.radio_station and t.radio_station.homepage else None)
            or t.url
            or (t.spotify_meta.spotify_url if t.spotify_meta else None)
        )
        label = f"[{t.title}]({link})" if link else t.title
        dur = "\U0001f534 Live" if t.is_stream else _fmt_duration(t.duration)
        lines.append(
            f"**Now playing:** {label} \u00b7 {dur}"
            f" \u00b7 requested by {t.requester}"
        )
    if gm.queue:
        for i, t in enumerate(list(gm.queue)[:10], 1):
            link = (
                (t.radio_station.homepage if t.radio_station and t.radio_station.homepage else None)
                or t.url
                or (t.spotify_meta.spotify_url if t.spotify_meta else None)
            )
            label = f"[{t.title}]({link})" if link else t.title
            dur = "\U0001f534 Live" if t.is_stream else _fmt_duration(t.duration)
            lines.append(f"`{i}.` {label} \u00b7 {dur}")
        if len(gm.queue) > 10:
            lines.append(f"\u2026 and {len(gm.queue) - 10} more.")
    elif not gm.current:
        lines.append("Queue is empty \u2014 use `/play <song or link>` to add something.")
    embed = discord.Embed(
        title="\U0001f3b6 Queue",
        color=COLOR_MUSIC,
        description="\n".join(lines)[:4000],
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="help", description="Show how to use the bot.")
async def cmd_help(interaction):
    embed = discord.Embed(
        title="Truss Bot",
        color=COLOR_FREE,
        description=(
            "I keep you posted on the latest free games from the Epic Games Store "
            "\u2014 and I can play music in your voice channel.\n\n"
            "**Free games**\n"
            "\u2022 **/free** \u2014 show the current free game(s)\n"
            "\u2022 **/next** \u2014 show the upcoming free game(s)\n"
            "\u2022 **/set_channel** \u2014 set where I post announcements (admin)\n\n"
            "**Music**\n"
            "\u2022 **/play** \u2014 search by song name (e.g. `/play drake headlines`), or paste a YouTube/Spotify link\n"
            "\u2022 **/radio** \u2014 search and play a live radio station (optional `country` filter)\n"
            "\u2022 **/radio_search** \u2014 browse live radio stations and pick one from a menu\n"
            "\u2022 **/queue** \u2014 what's playing and what's up next\n"
            "\u2022 **/pause**, **/resume**, **/skip**, **/stop** \u2014 playback controls (anyone can `/skip` anytime)\n\n"
            "**Movie night**\n"
            "• **/movienight start** — start a vote (pick a genre, or leave empty for trending picks)\n"
            "• **/movienight cancel** — stop the running vote\n"
            "Click the number buttons to vote; the winner gets a **Schedule watch "
            "night** button that creates a Discord event.\n\n"
            "**Game night**\n"
            "• **/gamenight start** — vote on a game to play together: coop, party, "
            "browser (free, no downloads) or surprise mode\n"
            "• **/gamenight cancel** — stop the running vote\n"
            "Same button voting as movie night; the winner gets a **Schedule game "
            "night** button. Co-op/party/surprise need a free RAWG key (RAWG_API_KEY "
            "in .env); browser mode works without one.\n\n"
            "**Game torrents**\n"
            "• **/torrent** — search The Pirate Bay and the FitGirl/DODI repack "
            "sites for a game; get up to two safe magnet links (only you see "
            "the results)\n\n"
            "Spotify links play the YouTube match (Spotify doesn't allow bots to stream "
            "their own audio). Music needs this bot process running with ffmpeg installed."
        ),
    )
    embed.set_footer(text="Epic Games Free Game Bot \u00b7 100% free & open source")
    await interaction.response.send_message(embed=embed)

# ---------------------------------------------------------------------------
# Movie night slash commands
# ---------------------------------------------------------------------------
# discord.py 2.7: groups are app_commands.Group objects registered with
# tree.add_command further down (CommandTree has no .group() decorator).
movienight_group = app_commands.Group(
    name="movienight",
    description="Vote on what movie to watch together (/movienight start).",
)


@movienight_group.command(
    name="start",
    description="Start a movie vote (genre optional; default: trending picks).")
@app_commands.describe(
    genre="Genre to pull candidates from (empty = trending picks)",
    hours="How long voting stays open, in hours (1-72, default 24)",
)
@app_commands.choices(genre=[app_commands.Choice(name=g, value=g) for g in sorted(GENRES)])
async def cmd_movienight_start(interaction, genre: str | None = None, hours: int | None = None):
    try:
        if hours is not None:
            hours = max(1, min(72, hours))  # self-validate the range
        await bot._start_vote(interaction, genre, hours)
    except MovieError as exc:
        message = f"\u26a0\ufe0f {exc}"
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except Exception as exc:
        log.error("movienight start failed: %s", exc, exc_info=True)
        message = "\u26a0\ufe0f Something went wrong — check the bot's console for details."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


@movienight_group.command(name="cancel", description="Cancel the running movie vote.")
async def cmd_movienight_cancel(interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "Movie night commands only work inside a server.", ephemeral=True)
        return
    vote = bot._active_vote(guild)
    if vote is None:
        await interaction.response.send_message("No vote is running.", ephemeral=True)
        return
    allowed = (interaction.user.id == vote.started_by
               or interaction.user.guild_permissions.manage_guild)
    if not allowed:
        await interaction.response.send_message(
            "Only the person who started the vote (or a server admin) "
            "can cancel it.", ephemeral=True)
        return
    await bot._end_vote(vote, cancelled_by=interaction.user.display_name)
    await interaction.response.send_message("\u274c Vote cancelled.", ephemeral=True)


bot.tree.add_command(movienight_group)


# ---------------------------------------------------------------------------
# Game night slash commands
# ---------------------------------------------------------------------------
gamenight_group = app_commands.Group(
    name="gamenight",
    description="Vote on what game to play together (/gamenight start).",
)


@gamenight_group.command(
    name="start",
    description="Start a game vote (mode: coop, party, browser, surprise).")
@app_commands.describe(
    mode="What to pick from: coop (co-op games), party (party/local), "
         "browser (free browser games, no key needed), surprise (top-rated)",
    genre="Genre to pull candidates from (coop/party/surprise only)",
    hours="How long voting stays open, in hours (1-72, default 24)",
)
@app_commands.choices(
    mode=[app_commands.Choice(name=f"{label} ({key})", value=key)
          for key, (label, _) in GAME_MODES.items()],
    genre=[app_commands.Choice(name=g, value=g) for g in sorted(GAME_GENRES)],
)
async def cmd_gamenight_start(interaction, mode: str = "coop",
                              genre: str | None = None,
                              hours: int | None = None):
    try:
        if hours is not None:
            hours = max(1, min(72, hours))  # self-validate the range
        await bot._start_game_vote(interaction, mode, genre, hours)
    except (GameError, MovieError) as exc:
        message = f"\u26a0\ufe0f {exc}"
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except Exception as exc:
        log.error("gamenight start failed: %s", exc, exc_info=True)
        message = "\u26a0\ufe0f Something went wrong — check the bot's console for details."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


@gamenight_group.command(name="cancel", description="Cancel the running game vote.")
async def cmd_gamenight_cancel(interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "Game night commands only work inside a server.", ephemeral=True)
        return
    vote = bot._active_game_vote(guild)
    if vote is None:
        await interaction.response.send_message("No game vote is running.",
                                                ephemeral=True)
        return
    allowed = (interaction.user.id == vote.started_by
               or interaction.user.guild_permissions.manage_guild)
    if not allowed:
        await interaction.response.send_message(
            "Only the person who started the vote (or a server admin) "
            "can cancel it.", ephemeral=True)
        return
    await bot._end_game_vote(vote, cancelled_by=interaction.user.display_name)
    await interaction.response.send_message("\u274c Game vote cancelled.",
                                            ephemeral=True)


bot.tree.add_command(gamenight_group)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def _parse_args():
    parser = argparse.ArgumentParser(description="Epic Games Free Game Bot")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Check for a new free game once, post it if it changed, then exit. "
        "Run this manually (e.g. once a week) instead of keeping the bot running.",
    )
    return parser.parse_args()


def main():
    args = _parse_args()
    if not TOKEN:
        log.critical(
            "DISCORD_TOKEN is not set. Create a .env file with your bot token "
            "(see README.md) and try again."
        )
        raise SystemExit(1)
    if not FFMPEG_PATH:
        log.warning(
            "ffmpeg not found \u2014 music playback won't work. Install ffmpeg "
            "(e.g. 'sudo pacman -S ffmpeg' or 'sudo apt install ffmpeg') or set "
            "FFMPEG_PATH in .env. Free-game features still work."
        )
    if not TMDB_API_KEY:
        log.warning(
            "TMDB_API_KEY not set — /movienight won't work until you add a free "
            "TMDb API key to .env (see README.md)."
        )
    if not RAWG_API_KEY:
        log.warning(
            "RAWG_API_KEY not set — /gamenight coop/party/surprise modes won't "
            "work until you add a free RAWG key to .env (browser mode still "
            "works, see README.md)."
        )
    bot.once_mode = args.once
    bot.run(TOKEN)


if __name__ == "__main__":
    main()