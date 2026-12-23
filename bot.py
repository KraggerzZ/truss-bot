#!/usr/bin/env python3
"""
Epic Games Free Game Bot + Music
--------------------------------
A Discord bot that keeps you posted on the latest free games from the
Epic Games Store, and doubles as a music bot: stream tracks from YouTube
links or Spotify links (tracks, albums, and playlists, matched on YouTube)
straight into a voice channel.

100% free & open source. Uses only Epic's public, unauthenticated store
API and public YouTube/Spotify endpoints -- no API keys, no paid services.
Music playback requires ffmpeg and the bot process running.
"""

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import aiohttp
import discord
import yt_dlp
from discord import app_commands
from dotenv import load_dotenv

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
    "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -nostdin"
)

# Cap how many videos we pull from a YouTube playlist in one go.
MAX_PLAYLIST_ITEMS = 100

# Where downloaded track audio is cached (files are deleted as tracks finish).
AUDIO_CACHE_DIR = BASE_DIR / "audio_cache"

YDL_OPTS = {"quiet": True, "no_warnings": True, "noplaylist": True}
YDL_FLAT_OPTS = {"quiet": True, "no_warnings": True, "extract_flat": True}


def load_config():
    """Load the persisted bot config (announcement channel, last announced)."""
    if CONFIG_FILE.exists():
        try:
            return json.loads(CONFIG_FILE.read_text())
        except Exception as exc:
            log.warning("Could not read config file: %s", exc)
    return {}


def save_config(cfg):
    """Persist the bot config to disk."""
    try:
        CONFIG_FILE.write_text(json.dumps(cfg, indent=2))
    except Exception as exc:
        log.warning("Could not save config file: %s", exc)


config = load_config()

# ---------------------------------------------------------------------------
# Epic Games Store API
# ---------------------------------------------------------------------------
async def fetch_free_games():
    """Fetch the raw free-games feed from the Epic Games Store API."""
    async with aiohttp.ClientSession() as session:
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


async def get_free_games():
    """Return (current_free_games, upcoming_free_games)."""
    data = await fetch_free_games()
    elements = (
        data.get("data", {})
        .get("Catalog", {})
        .get("searchStore", {})
        .get("elements", [])
    )
    return parse_free_games(elements)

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
    filepath: str | None = None     # local audio file, downloaded right before playback
    spotify_meta: SpotifyTrackMeta | None = None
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
            yt_url, yt_dur, _ = await _match_spotify_track_on_youtube(meta)
            track = Track(
                url=yt_url,
                title=meta.display_title,
                source="Spotify",
                duration=yt_dur,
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

    # Single video / anything else yt-dlp supports.
    try:
        info = await _yt_extract(url, YDL_OPTS)
    except Exception as exc:
        raise MusicError(f"Couldn't load that link: {exc}") from exc
    track = Track(
        url=info.get("webpage_url") or url,
        title=info.get("title") or "Untitled",
        source="YouTube",
        duration=info.get("duration"),
        requester=requester,
        thumbnail=info.get("thumbnail"),
    )
    return [track], None


def _yt_download_sync(track):
    """Download a track's audio to a local file and return its path.

    Why download instead of streaming the URL directly: Google's CDN rejects
    stream URLs fetched by anything other than yt-dlp's own client (403
    Forbidden), so handing the URL straight to ffmpeg fails. yt-dlp's
    downloader satisfies those requirements, so we download the audio and
    play the local file.
    """
    AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": "bestaudio/best",
        "outtmpl": str(AUDIO_CACHE_DIR / f"{uuid.uuid4().hex[:8]}_%(id)s.%(ext)s"),
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(track.url, download=True)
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
        return path


async def download_track_audio(track):
    """Download a track's audio off the event loop."""
    return await asyncio.to_thread(_yt_download_sync, track)


class GuildMusic:
    """Per-server music state: queue, current track, and where to post updates."""

    def __init__(self, guild):
        self.guild = guild
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.channel = None          # text channel for "now playing" messages
        self.lock = asyncio.Lock()   # guards queue mutations
        self.loading: bool = False   # true while matching/downloading the next track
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
        # Clear leftover audio files from previous runs (e.g. after a crash).
        try:
            if AUDIO_CACHE_DIR.exists():
                for leftover in AUDIO_CACHE_DIR.iterdir():
                    try:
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
        for guild in targets:
            try:
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                log.info("Synced %d commands for %s", len(synced), guild.name)
            except Exception as exc:
                log.warning("Failed to sync commands for %s: %s", guild.name, exc)

    async def on_ready(self):
        log.info("Logged in as %s (%s)", self.user, self.user.id)
        # Sync slash commands for every guild we're in (instant availability).
        await self._sync_commands()
        # Do an initial check so the first free game is announced right away.
        await self._check_and_announce()
        # In once-mode we're done -- shut the client down and let the process exit.
        if self.once_mode:
            log.info("Once-mode complete; closing the client.")
            await self.close()
            return
        # Otherwise, start the hourly free-game check.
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

        for guild in self.guilds:
            channel = self._announcement_channel_for(guild)
            if not channel:
                continue
            embeds = [build_free_game_embed(g) for g in current]
            # Add a "next up" note to the first embed if available.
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
            try:
                await channel.send(embeds=embeds)
                log.info("Announced free game(s) in %s (%s)", guild.name, channel.name)
            except Exception as exc:
                log.error("Failed to send announcement in %s: %s", guild.name, exc)

        config["last_announced"] = ids
        save_config(config)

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
        """Remove a track's downloaded audio file."""
        path = track.filepath
        if path:
            try:
                os.remove(path)
            except OSError:
                pass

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
                        gm.queue.clear()
                        gm.current = None
                        return
                    if not gm.queue:
                        break
                    track = gm.queue.popleft()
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
                        gm.loading_track = None
                        audio = discord.FFmpegPCMAudio(
                            track.url,
                            executable=FFMPEG_PATH or "ffmpeg",
                            before_options=FFMPEG_STREAM_BEFORE_OPTS,
                            options="-vn",
                        )
                        try:
                            vc.play(audio, after=self._after_cb(gm))
                        except Exception as exc:
                            log.error(
                                "Failed to start radio stream %s in %s: %s",
                                track.title,
                                gm.guild.name,
                                exc,
                            )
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

                try:
                    track.filepath = await download_track_audio(track)
                except MusicError as exc:
                    log.warning("Skipping %s: %s", track.title, exc)
                    await self._post(gm, content=f"\u26a0\ufe0f {exc}")
                    async with gm.lock:
                        gm.loading_track = None
                        gm.skip_loading = False
                    continue
                except Exception as exc:
                    log.error("Failed to download %s: %s", track.title, exc)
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
                        gm.queue.clear()
                        gm.current = None
                        gm.loading_track = None
                        return
                    gm.current = track
                    gm.loading_track = None
                    audio = discord.FFmpegPCMAudio(track.filepath, executable=FFMPEG_PATH or "ffmpeg")
                    try:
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
                await self._post(gm, embed=build_now_playing_embed(track))
                return

            # Queue empty -- leave the voice channel.
            vc = gm.guild.voice_client
            if vc is not None and vc.is_connected():
                try:
                    await vc.disconnect()
                except Exception:
                    pass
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
        async with gm.lock:
            if gm.current:
                self._delete_track_file(gm.current)
            gm.queue.clear()
            gm.current = None
            gm.loading_track = None
            if gm.loading:
                gm.skip_loading = True
            vc = gm.guild.voice_client
        if vc is None:
            return
        if vc.is_playing() or vc.is_paused():
            vc.stop()  # the after-callback sees the empty queue and disconnects
        elif vc.is_connected():
            try:
                await vc.disconnect()
            except Exception:
                pass

    async def on_voice_state_update(self, member, before, after):
        """Clean up music state if the bot itself gets disconnected from voice."""
        if self.user is None or member.id != self.user.id:
            return
        guild = member.guild
        gm = self.music_guilds.get(guild.id) if guild else None
        if gm and after.channel is None:
            if gm.current:
                self._delete_track_file(gm.current)
            gm.queue.clear()
            gm.current = None
            log.info("Bot was disconnected from voice in %s; music state cleared.", guild.name)

    async def close(self):
        if self.announcement_task:
            self.announcement_task.cancel()
        for gm in list(self.music_guilds.values()):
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
    try:
        current, upcoming = await get_free_games()
    except Exception:
        await interaction.response.send_message(
            "Couldn't reach the Epic Games Store right now. Try again in a bit.",
            ephemeral=True,
        )
        return
    if not current and not upcoming:
        await interaction.response.send_message("No free games found right now.", ephemeral=True)
        return
    embeds = [build_free_game_embed(g) for g in current]
    embeds += [build_free_game_embed(g, is_upcoming=True) for g in upcoming]
    await interaction.response.send_message(embeds=embeds)


@bot.tree.command(name="next", description="Show the upcoming free game(s) on the Epic Games Store.")
async def cmd_next(interaction):
    try:
        _, upcoming = await get_free_games()
    except Exception:
        await interaction.response.send_message(
            "Couldn't reach the Epic Games Store right now. Try again in a bit.",
            ephemeral=True,
        )
        return
    if not upcoming:
        await interaction.response.send_message("No upcoming free games found right now.", ephemeral=True)
        return
    embeds = [build_free_game_embed(g, is_upcoming=True) for g in upcoming]
    await interaction.response.send_message(embeds=embeds)


@bot.tree.command(name="set_channel", description="Set the channel where free game announcements are posted (admin only).")
async def cmd_set_channel(interaction, channel: discord.TextChannel):
    guild = interaction.guild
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
# Music slash commands
# ---------------------------------------------------------------------------
@bot.tree.command(name="play", description="Play music by song name, YouTube link/playlist, or Spotify link.")
@app_commands.describe(query="A song name (e.g. drake headlines), YouTube link/playlist, or Spotify link")
async def cmd_play(interaction, query: str):
    try:
        if interaction.guild is None:
            raise MusicError("Music commands only work inside a server.")
        guild = interaction.guild
        gm = bot._guild_music(guild)
        await interaction.response.defer()
        await bot._ensure_voice(interaction)
        tracks, note = await resolve_track(query, interaction.user.display_name)
        async with gm.lock:
            gm.channel = interaction.channel
            gm.queue.extend(tracks)
            vc = guild.voice_client
            idle = (vc is None or not (vc.is_playing() or vc.is_paused())) and not gm.loading
            if idle:
                gm.loading = True
        if idle:
            await bot._play_next(gm)
        first = tracks[0]
        if len(tracks) == 1:
            if idle and gm.current is None:
                await interaction.followup.send(
                    f"\u26a0\ufe0f Couldn't start playback for **{first.title}**.",
                    ephemeral=True,
                )
                return
            verb = "Playing" if idle else "Queued"
            extra = " _(Spotify link \u2192 YouTube match)_" if first.source == "Spotify" else ""
            if not idle and gm.current and gm.current.is_stream:
                extra += " _(live radio is playing \u2014 use /skip to switch now)_"
            dur = f" \u00b7 {_fmt_duration(first.duration)}" if first.duration else ""
            await interaction.followup.send(f"\u25b6\ufe0f {verb}: **{first.title}**{extra}{dur}")
        else:
            if first.source == "Spotify":
                suffix = note or ""
                await interaction.followup.send(
                    f"\u2795 Queued **{len(tracks)}** tracks{suffix}"
                )
            else:
                suffix = note or ""
                await interaction.followup.send(
                    f"\u2795 Queued **{len(tracks)}** tracks from that playlist{suffix}"
                )
    except MusicError as exc:
        message = f"\u26a0\ufe0f {exc}"
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except Exception as exc:
        log.error("play command failed: %s", exc, exc_info=True)
        message = "\u26a0\ufe0f Something went wrong \u2014 check the bot's console for details."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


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
    if not playing and not gm.queue:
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
        title="Epic Games Free Game Bot",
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
            "Spotify links play the YouTube match (Spotify doesn't allow bots to stream "
            "their own audio). Music needs this bot process running with ffmpeg installed."
        ),
    )
    embed.set_footer(text="Epic Games Free Game Bot \u00b7 100% free & open source")
    await interaction.response.send_message(embed=embed)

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
    bot.once_mode = args.once
    bot.run(TOKEN)


if __name__ == "__main__":
    main()