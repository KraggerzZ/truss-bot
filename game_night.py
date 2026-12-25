"""
Game Night voting for Truss Bot
-------------------------------
/gamenight start helps members pick a game to play together. Candidates come
from RAWG (coop / party / surprise modes, needs a free RAWG_API_KEY) or from a
curated list of free browser games (browser mode, needs no key at all). The
vote flow mirrors movie night: numbered button vote, winner announcement, and
an optional Discord Scheduled Event via the same 'when' parser.

Everything here is pure logic + thin API wrappers so the parsing/voting parts
are unit-testable without network or a Discord session.
"""

import asyncio
import logging
import random
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import aiohttp
import discord

from movie_night import (
    DEFAULT_VOTE_HOURS,
    MovieError,
    parse_when,
    suggest_default_when,
)

log = logging.getLogger("EpicBot.GameNight")

__all__ = [
    "DEFAULT_VOTE_HOURS",
    "GameError",
    "GameVote",
    "GameVoteView",
    "GameWinnerView",
    "build_vote_embed",
    "build_winner_embed",
    "compute_winner",
    "fetch_candidates",
    "fetch_extras",
    "parse_when",
    "suggest_default_when",
]

# ---------------------------------------------------------------------------
# RAWG access
# ---------------------------------------------------------------------------
RAWG_API = "https://api.rawg.io/api"

# Game modes: label -> (RAWG tags to try, in order of preference).
GAME_MODES = {
    "coop": ("Co-op", ("co-op",)),
    "party": ("Party / local multiplayer", ("party", "local-multiplayer")),
    "surprise": ("Surprise picks", ()),
    "browser": ("Browser games (no downloads)", ()),
}

# Display name -> RAWG genre slug.
GAME_GENRES = {
    "Action": "action",
    "Adventure": "adventure",
    "Arcade": "arcade",
    "Card": "card",
    "Casual": "casual",
    "Fighting": "fighting",
    "Indie": "indie",
    "Platformer": "platformer",
    "Puzzle": "puzzle",
    "Racing": "racing",
    "Shooter": "shooter",
    "Simulation": "simulation",
    "Sports": "sports",
    "Strategy": "strategy",
}

# How many candidates a vote offers (buttons are laid out in rows of 5).
MAX_CANDIDATES = 8

# Quality floors (RAWG rating count) tried in order until we have enough.
# RAWG's -rating ordering surfaces obscure high-rated games with a handful of
# ratings, so the ratings-count floor is the real quality gate. Surprise mode
# orders by -added instead (recently-added mainstream titles).
_RATINGS_FLOORS = {"coop": (500, 100, 0), "party": (100, 30, 0),
                   "surprise": (100, 0)}
_ORDERING = {"coop": "-rating", "party": "-rating", "surprise": "-added"}

# Runtime tag-id cache: slug -> id.
_tag_cache: dict = {}


class GameError(Exception):
    """A user-facing game-night error with a friendly message."""


async def _rawg_get(api_key, path, params=None):
    """GET one RAWG endpoint and return parsed JSON. Raises GameError."""
    query = {"key": api_key}
    query.update(params or {})
    # Bound the request so a hung connection can't stall a vote forever;
    # timeouts surface as GameError like other request failures.
    timeout = aiohttp.ClientTimeout(total=30)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{RAWG_API}{path}", params=query) as resp:
                if resp.status in (401, 403):
                    raise GameError(
                        "RAWG rejected the API key. Check RAWG_API_KEY in .env "
                        "(get a free key at https://rawg.io/apidocs)."
                    )
                if resp.status == 429:
                    raise GameError(
                        "RAWG is rate-limiting us right now — try again in a bit.")
                if resp.status >= 400:
                    raise GameError(f"RAWG request failed (HTTP {resp.status}).")
                return await resp.json()
    except GameError:
        raise
    except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
        raise GameError("Couldn't reach RAWG right now — try again in a bit.") from exc


async def _resolve_tag(api_key, slug):
    """Resolve a RAWG tag slug to its id (cached). Falls back to the slug."""
    if slug in _tag_cache:
        return _tag_cache[slug]
    tag_id = slug
    try:
        data = await _rawg_get(api_key, "/tags",
                               {"search": slug, "page_size": 10})
        results = data.get("results", [])
        best = None
        for t in results:
            if t.get("slug") == slug:
                best = t
                break
            if best is None and t.get("language") in (None, "eng"):
                best = t
        if best is not None:
            tag_id = best["id"]
        # Only cache successful lookups: transient GameError failures must
        # stay uncached so a later retry can succeed.
        _tag_cache[slug] = tag_id
    except GameError as exc:
        log.warning("RAWG tag lookup failed for %s: %s", slug, exc)
    return tag_id


@dataclass
class GameCandidate:
    rawg_id: int | None
    name: str
    year: str
    rating: float | None      # RAWG scale is 0-5
    ratings_count: int
    blurb: str
    url: str
    image: str | None = None
    tags: list = field(default_factory=list)
    platforms: list = field(default_factory=list)
    website: str | None = None
    browser: bool = False

    @property
    def tiebreak_key(self):
        """Higher is better: RAWG rating, then number of ratings."""
        return ((self.rating or 0.0), self.ratings_count)


def _strip_html(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", text).strip()


def _normalize_candidate(entry):
    """Turn a raw RAWG game object into a GameCandidate (or None if unusable)."""
    name = entry.get("name") or ""
    if not name:
        return None
    released = entry.get("released") or ""
    year = released[:4] if len(released) >= 4 else ""
    rating = entry.get("rating")
    # Prefer the permalink; fall back to the canonical RAWG page built from
    # the slug (some list responses omit permalink).
    url = entry.get("permalink")
    if not url:
        slug = entry.get("slug")
        url = f"https://rawg.io/games/{slug}" if slug else ""
    return GameCandidate(
        rawg_id=entry.get("id"),
        name=name,
        year=year,
        rating=round(float(rating), 1) if rating else None,
        ratings_count=int(entry.get("ratings_count") or 0),
        blurb="",
        url=url,
        image=entry.get("background_image"),
        tags=[t.get("name") for t in (entry.get("tags") or [])
              if t.get("name")][:5],
        platforms=[p.get("platform", {}).get("name") or p.get("name", "")
                   for p in (entry.get("parent_platforms") or [])
                   if isinstance(p, dict)],
        website=entry.get("website"),
    )


# ---------------------------------------------------------------------------
# Curated browser games (verified free, playable in-browser, no downloads)
# ---------------------------------------------------------------------------
BROWSER_GAMES = [
    {"name": "Among Us", "url": "https://among.us",
     "blurb": "Social deduction: fix the ship, find the impostor.",
     "players": "4-15 players"},
    {"name": "Codenames", "url": "https://codenames.game",
     "blurb": "Word association team game with spies and civilians.",
     "players": "4+ players, 2 teams"},
    {"name": "Gartic Phone", "url": "https://garticphone.com",
     "blurb": "Drawing telephone: pass a doodle down the line.",
     "players": "3+ players"},
    {"name": "Skribbl.io", "url": "https://skribbl.io",
     "blurb": "Draw-and-guess party game, private rooms available.",
     "players": "2+ players"},
    {"name": "Gartic.io", "url": "https://gartic.io",
     "blurb": "Fast-paced online drawing and guessing.",
     "players": "2+ players"},
    {"name": "Krunker", "url": "https://krunker.io",
     "blurb": "Fast browser FPS with team modes.",
     "players": "Teams / FFA"},
    {"name": "Tribals.io", "url": "https://tribals.io",
     "blurb": "Simple arena shooter, instant join.",
     "players": "FFA / teams"},
    {"name": "Shell Shockers", "url": "https://shellshock.io",
     "blurb": "Egg-themed FPS with team modes.",
     "players": "Teams / FFA"},
    {"name": "Stumble Guys", "url": "https://poki.com/en/g/stumble-guys",
     "blurb": "Fall Guys-style obstacle race party game.",
     "players": "Battle royale party"},
]


def _browser_candidate(entry):
    return GameCandidate(
        rawg_id=None,
        name=entry["name"],
        year="",
        rating=None,
        ratings_count=0,
        blurb=entry["blurb"],
        url=entry["url"],
        browser=True,
    )


async def fetch_candidates(api_key, mode, genre=None, limit=MAX_CANDIDATES,
                          now=None):
    """Return up to `limit` GameCandidate objects for the given mode.

    browser mode picks from the curated list and needs no API key. The other
    modes query RAWG (highest-rated first, quality floor relaxed if thin).
    """
    if mode not in GAME_MODES:
        raise GameError(f"Unknown mode '{mode}'.")
    if mode == "browser":
        picks = random.sample(BROWSER_GAMES, min(limit, len(BROWSER_GAMES)))
        return [_browser_candidate(e) for e in picks]
    if genre and genre not in GAME_GENRES:
        raise GameError(f"Unknown genre '{genre}'.")
    if not api_key:
        raise GameError(
            f"{GAME_MODES[mode][0]} mode needs a free RAWG API key: "
            "register at https://rawg.io/apidocs, add it to the bot's .env "
            "as RAWG_API_KEY and restart the bot. (Browser mode works "
            "without any key.)"
        )

    now = now or datetime.now().astimezone()
    today = now.date().isoformat()
    label, tag_slugs = GAME_MODES[mode]
    floors = _RATINGS_FLOORS[mode]
    # Try each tag separately (RAWG ANDs multiple tags, which is too strict),
    # relaxing the client-side ratings-count floor until we have enough.
    candidates = []
    seen = set()
    enough = min(5, limit)
    for tag in (tag_slugs or (None,)):
        tag_id = str(await _resolve_tag(api_key, tag)) if tag else None
        for floor in floors:
            params = {
                "ordering": _ORDERING[mode],
                "exclude_additions": "true",
                "dates": f"1970-01-01,{today}",
                "page_size": 40,
            }
            if tag_id:
                params["tags"] = tag_id
            if genre:
                params["genres"] = GAME_GENRES[genre]
            data = await _rawg_get(api_key, "/games", params)
            for entry in data.get("results", []):
                if not entry.get("id") or entry["id"] in seen:
                    continue
                cand = _normalize_candidate(entry)
                if not cand or (cand.rating or 0) < 3.5:
                    continue
                if floor and cand.ratings_count < floor:
                    continue
                seen.add(entry["id"])
                candidates.append(cand)
                if len(candidates) >= limit:
                    break
            if len(candidates) >= limit or len(candidates) >= enough:
                break
        if len(candidates) >= enough:
            break
    if not candidates:
        raise GameError(
            f"No suitable {label} games found — try another mode or genre.")
    return candidates[:limit]


async def fetch_extras(api_key, candidate):
    """Fetch description, screenshots and website for a winner (best effort)."""
    info = {"description": None, "screenshots": [], "website": None}
    if candidate.browser or not candidate.rawg_id:
        return info
    try:
        details = await _rawg_get(api_key, f"/games/{candidate.rawg_id}")
        desc = _strip_html(details.get("description") or
                           details.get("description_raw") or "")
        if desc:
            info["description"] = desc[:400]
        info["website"] = details.get("website")
        shots = details.get("short_screenshots") or []
        info["screenshots"] = [s.get("image") for s in shots[:3]
                               if s.get("image")]
    except GameError as exc:
        log.warning("RAWG details failed for %s: %s", candidate.name, exc)
    return info


# ---------------------------------------------------------------------------
# Vote state (mirrors movie_night.MovieVote)
# ---------------------------------------------------------------------------
COLOR_VOTE = discord.Color(0x22C55E)    # green
COLOR_WINNER = discord.Color(0xF59E0B)  # amber


@dataclass
class GameVote:
    guild_id: int
    channel_id: int
    started_by: int
    started_by_name: str
    mode: str
    genre: str | None
    candidates: list
    votes: dict = field(default_factory=dict)  # user_id -> candidate index
    message: object = None
    end_time: datetime | None = None
    view: object = None
    end_task: asyncio.Task | None = None
    cancelled: bool = False

    def counts(self):
        out = [0] * len(self.candidates)
        for idx in self.votes.values():
            out[idx] += 1
        return out

    def total_votes(self):
        return len(self.votes)


def compute_winner(vote):
    """Return the winning candidate index, or None if nobody voted.

    Most votes wins; ties break toward the higher-rated game, then the
    earlier candidate.
    """
    if not vote.votes:
        return None
    counts = vote.counts()
    best = max(counts)
    tied = [i for i, c in enumerate(counts) if c == best]
    if len(tied) == 1:
        return tied[0]
    best_key = max(vote.candidates[i].tiebreak_key for i in tied)
    top = [i for i in tied if vote.candidates[i].tiebreak_key == best_key]
    return min(top)


def _ts(dt):
    """Discord timestamp markup for a datetime."""
    return f"<t:{int(dt.timestamp())}:F>"


def _mode_label(vote):
    return GAME_MODES[vote.mode][0]


def _candidate_line(cand, n_votes):
    vote_str = f" — {n_votes} vote{'s' if n_votes != 1 else ''}" if n_votes else ""
    if cand.browser:
        players = ""
        for entry in BROWSER_GAMES:
            if entry["url"] == cand.url:
                players = f" · {entry['players']}"
                break
        return f"**{cand.name}**{players} — {cand.blurb}{vote_str}"
    rating = f" ★{cand.rating}/5" if cand.rating else ""
    year = f" ({cand.year})" if cand.year else ""
    return f"**{cand.name}**{year}{rating}{vote_str}"


def build_vote_embed(vote):
    """The vote message embed: numbered candidates with live counts."""
    counts = vote.counts()
    lines = [f"{i + 1}. {_candidate_line(c, counts[i])}"
             for i, c in enumerate(vote.candidates)]
    genre = f" · genre: **{vote.genre}**" if vote.genre else ""
    embed = discord.Embed(
        title="\U0001f3ae Game Night Vote",
        color=COLOR_VOTE,
        description=(
            f"Mode: **{_mode_label(vote)}**{genre} — pick your favorite and "
            f"click its number below (click again to retract).\n\n" + "\n".join(lines)
        ),
    )
    if vote.end_time:
        embed.set_footer(
            text=(f"Voting ends {_ts(vote.end_time)} · "
                  f"started by {vote.started_by_name} · {vote.total_votes()} vote(s) cast")
        )
    return embed


def build_winner_embed(vote, winner, extras):
    """The announcement embed posted when voting ends."""
    counts = vote.counts()
    idx = _idx_of(vote, winner)
    embed = discord.Embed(
        title=f"\U0001f3c6 {winner.name}" + (f" ({winner.year})" if winner.year else ""),
        url=winner.url or None,
        color=COLOR_WINNER,
        description=(winner.blurb or extras.get("description")
                     or "No description available.")[:1000],
    )
    fields = []
    if winner.rating:
        fields.append(("\u2b50 Rating", f"{winner.rating}/5", True))
    fields.append(("\U0001f465 Votes", f"{counts[idx]}", True))
    if winner.platforms:
        fields.append(("\U0001f579\ufe0f Platforms",
                       ", ".join(winner.platforms[:4]), False))
    if winner.tags:
        fields.append(("\U0001f3f7\ufe0f Tags", ", ".join(winner.tags), False))
    links = []
    if winner.url:
        if winner.browser:
            links.append(f"[\u25b6\ufe0f Play in browser]({winner.url})")
        else:
            links.append(f"[RAWG page]({winner.url})")
    if winner.website:
        links.append(f"[Official site]({winner.website})")
    elif extras.get("website"):
        links.append(f"[Official site]({extras['website']})")
    if links:
        fields.append(("\U0001f517 Links", " · ".join(links), False))
    for name, value, inline in fields:
        embed.add_field(name=name, value=value, inline=inline)
    image = winner.image or (extras.get("screenshots") or [None])[0]
    if image:
        embed.set_image(url=image)
    # RAWG's free tier requires attribution with an active link; the embed
    # title already links to rawg.io when a url is available, and this names
    # the source explicitly.
    source = "RAWG" if not winner.browser else "curated browser games"
    embed.set_footer(
        text=f"Data: {source} · game night vote · {_mode_label(vote)} · "
             f"winner with {vote.total_votes()} vote(s) cast")
    return embed


def _idx_of(vote, candidate):
    for i, c in enumerate(vote.candidates):
        if c.rawg_id == candidate.rawg_id and c.name == candidate.name:
            return i
    return 0


# ---------------------------------------------------------------------------
# Views: vote buttons + winner scheduling (mirror movie_night views)
# ---------------------------------------------------------------------------
def _keycap(n):
    """Unicode keycap emoji for button labels (1-9)."""
    return f"{n}\ufe0f\u20e3"


class GameVoteView(discord.ui.View):
    """Numbered vote buttons + an early-end button for the vote starter/admin."""

    def __init__(self, bot, vote):
        super().__init__(timeout=None)
        self.bot = bot
        self.vote = vote
        for i in range(len(vote.candidates)):
            btn = discord.ui.Button(
                emoji=_keycap(i + 1),
                style=discord.ButtonStyle.secondary,
                custom_id=f"gvn:v:{i}",
            )
            btn.callback = self._make_vote_cb(i)
            self.add_item(btn)
        end_btn = discord.ui.Button(
            emoji="\u23f9\ufe0f",
            style=discord.ButtonStyle.danger,
            label="End vote",
            custom_id="gvn:end",
        )
        end_btn.callback = self._end_cb
        self.add_item(end_btn)

    def _make_vote_cb(self, index):
        async def vote_cb(interaction):
            vote = self.bot.game_votes.get(interaction.guild.id)
            if vote is None or vote is not self.vote:
                await interaction.response.send_message(
                    "This vote has already ended.", ephemeral=True)
                return
            user_id = interaction.user.id
            current = vote.votes.get(user_id)
            if current == index:
                del vote.votes[user_id]  # toggle off
            else:
                vote.votes[user_id] = index
            await interaction.response.edit_message(
                embed=build_vote_embed(vote), view=self)
        return vote_cb

    async def _end_cb(self, interaction):
        vote = self.bot.game_votes.get(interaction.guild.id)
        if vote is None or vote is not self.vote:
            await interaction.response.send_message(
                "This vote has already ended.", ephemeral=True)
            return
        allowed = (interaction.user.id == vote.started_by
                   or interaction.user.guild_permissions.manage_guild)
        if not allowed:
            await interaction.response.send_message(
                "Only the person who started the vote (or a server admin) "
                "can end it early.", ephemeral=True)
            return
        await interaction.response.send_message(
            "\u23f9 Wrapping up the vote...", ephemeral=True)
        await self.bot._end_game_vote(vote)


class GameWhenModal(discord.ui.Modal):
    """Asks for the game-night time and schedules the Discord event."""

    def __init__(self, bot, guild_id, title, mode, started_by, suggested):
        super().__init__(title="Schedule game night",
                           custom_id=f"gvn_when:{guild_id}")
        self.bot = bot
        self.guild_id = guild_id
        self.title = title
        self.mode = mode
        self.started_by = started_by
        text_input = discord.ui.TextInput(
            custom_id="when",
            style=discord.TextStyle.short,
            placeholder="Friday 9pm · tomorrow 21:00 · 2026-12-19 21:00",
            default=suggested,
            required=True,
            max_length=100,
        )
        self.add_item(discord.ui.Label(
            text="When's game night?",
            component=text_input,
        ))

    async def on_submit(self, interaction):
        item = None
        for child in self.children:
            if isinstance(child, discord.ui.TextInput):
                item = child
                break
            comp = getattr(child, "component", None)
            if isinstance(comp, discord.ui.TextInput):
                item = comp
                break
        when_text = item.value if item else ""
        guild = interaction.guild
        try:
            when = parse_when(when_text, datetime.now().astimezone())
        except (MovieError, GameError) as exc:
            await interaction.response.send_message(f"\u26a0\ufe0f {exc}",
                                                    ephemeral=True)
            return

        # Anchor the event: scheduler's voice channel, else first VC, else
        # an external event (play via the linked game).
        vc = None
        member_voice = interaction.user.voice
        if member_voice and member_voice.channel:
            vc = member_voice.channel
        elif guild.voice_channels:
            vc = guild.voice_channels[0]

        end = when + timedelta(hours=3)
        await interaction.response.defer(ephemeral=True)
        try:
            if vc is not None:
                event = await guild.create_scheduled_event(
                    name=f"\U0001f3ae {self.title}"[:100],
                    start_time=when,
                    end_time=end,
                    entity_type=discord.EntityType.voice,
                    channel=vc,
                    privacy_level=discord.PrivacyLevel.guild_only,
                    description=(f"Game night: {self.title} · won the game "
                                 f"night vote."),
                )
            else:
                event = await guild.create_scheduled_event(
                    name=f"\U0001f3ae {self.title}"[:100],
                    start_time=when,
                    end_time=end,
                    entity_type=discord.EntityType.external,
                    location="https://discord.com",
                    privacy_level=discord.PrivacyLevel.guild_only,
                    description="Game night via the winning game's link.",
                )
        except discord.Forbidden:
            await interaction.followup.send(
                "\u26a0\ufe0f I'm missing the **Create Events** permission. "
                "Re-invite the bot with the updated permissions link in README.md.",
                ephemeral=True)
            return
        except Exception as exc:
            log.error("Failed to create scheduled event: %s", exc,
                      exc_info=True)
            await interaction.followup.send(
                "\u26a0\ufe0f Couldn't schedule the event — check the bot's console.",
                ephemeral=True)
            return

        await interaction.followup.send(
            f"\U0001f4c5 **{self.title}** is scheduled for {_ts(when)} "
            f"(<t:{int(when.timestamp())}:R>). Members can hit **Interested** "
            f"on the event and Discord will ping them when it starts.",
            ephemeral=True)


class GameWinnerView(discord.ui.View):
    """Winner announcement with a 'schedule it' button."""

    def __init__(self, bot, vote, winner, extras):
        super().__init__(timeout=None)
        self.bot = bot
        self.vote = vote
        self.winner = winner
        self.extras = extras
        btn = discord.ui.Button(
            emoji="\U0001f4c5",
            style=discord.ButtonStyle.success,
            label="Schedule game night",
            custom_id="gvn:schedule",
        )
        btn.callback = self._schedule_cb
        self.add_item(btn)

    async def _schedule_cb(self, interaction):
        vote = self.vote
        allowed = (interaction.user.id == vote.started_by
                   or interaction.user.guild_permissions.manage_guild)
        if not allowed:
            await interaction.response.send_message(
                "Only the person who started the vote (or a server admin) "
                "can schedule game night.", ephemeral=True)
            return
        # Compute the suggestion at click time so it always reflects the
        # current day (a value captured at post time could already be stale).
        suggested = suggest_default_when(datetime.now().astimezone())
        mode = "browser" if self.winner.browser else vote.mode
        modal = GameWhenModal(self.bot, vote.guild_id, self.winner.name,
                              mode, vote.started_by, suggested)
        await interaction.response.send_modal(modal)
