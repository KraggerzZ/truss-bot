"""
Movie Night voting for Truss Bot
--------------------------------
/movienight start pulls candidate movies from TMDb (by genre, or trending
when no genre is given), posts a button vote, announces the winner, and can
schedule the watch party as a Discord Scheduled Event.

TMDb needs a free API key (TMDB_API_KEY in .env). Everything here is pure
logic + thin API wrappers so the parsing/voting parts are unit-testable
without network or a Discord session.
"""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import aiohttp
import discord

log = logging.getLogger("EpicBot.MovieNight")

# ---------------------------------------------------------------------------
# TMDb access
# ---------------------------------------------------------------------------
TMDB_API = "https://api.themoviedb.org/3"
TMDB_IMG = "https://image.tmdb.org/t/p/w500"
TMDB_PAGE = "https://www.themoviedb.org/movie/{id}"

# TMDb movie genre list (stable, public). Name -> id.
GENRES = {
    "Action": 28,
    "Adventure": 12,
    "Animation": 16,
    "Comedy": 35,
    "Crime": 80,
    "Documentary": 99,
    "Drama": 18,
    "Family": 10751,
    "Fantasy": 14,
    "History": 36,
    "Horror": 27,
    "Music": 10402,
    "Mystery": 9648,
    "Romance": 10749,
    "Science Fiction": 878,
    "TV Movie": 10770,
    "Thriller": 53,
    "War": 10752,
    "Western": 37,
}

# How many candidates a vote offers (buttons are laid out in rows of 5).
MAX_CANDIDATES = 8

# Default vote length and default watch-night time (when no time is given).
DEFAULT_VOTE_HOURS = 24
DEFAULT_WATCH_HOUR = 20  # 8 PM


class MovieError(Exception):
    """A user-facing movie-night error with a friendly message."""


async def _tmdb_get(api_key, path, params=None):
    """GET one TMDb endpoint and return parsed JSON. Raises MovieError."""
    query = {"language": "en-US"}
    query.update(params or {})
    headers = {}
    if api_key.startswith("eyJ"):
        # v4 read access token (JWT) -> Authorization header.
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        # v3 API key (32-char hex) -> query parameter.
        query["api_key"] = api_key
    # Bound the request so a hung connection can't stall a vote forever;
    # timeouts surface as MovieError like other request failures.
    timeout = aiohttp.ClientTimeout(total=30)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{TMDB_API}{path}", params=query,
                                   headers=headers) as resp:
                if resp.status == 401:
                    raise MovieError(
                        "TMDb rejected the API key. Check TMDB_API_KEY in .env "
                        "(get a free key at https://www.themoviedb.org/settings/api)."
                    )
                if resp.status == 429:
                    raise MovieError("TMDb is rate-limiting us right now — try again in a minute.")
                if resp.status >= 400:
                    raise MovieError(f"TMDb request failed (HTTP {resp.status}).")
                return await resp.json()
    except MovieError:
        raise
    except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
        raise MovieError("Couldn't reach TMDb right now — try again in a bit.") from exc


def _normalize_candidate(entry):
    """Turn a raw TMDb movie object into a Candidate (or None if unusable)."""
    title = entry.get("title") or entry.get("name") or ""
    if not title:
        return None
    release = entry.get("release_date") or ""
    year = release[:4] if len(release) >= 4 else ""
    rating = entry.get("vote_average") or None
    overview = (entry.get("overview") or "").strip()
    if len(overview) > 300:
        overview = overview[:297].rstrip() + "..."
    return Candidate(
        tmdb_id=entry["id"],
        title=title,
        year=year,
        rating=round(rating, 1) if rating else None,
        overview=overview,
        popularity=entry.get("popularity") or 0.0,
        url=TMDB_PAGE.format(id=entry["id"]),
        release_date=release,
    )


@dataclass
class Candidate:
    tmdb_id: int
    title: str
    year: str
    rating: float | None
    overview: str
    popularity: float
    url: str
    release_date: str = ""


async def fetch_candidates(api_key, genre=None, limit=MAX_CANDIDATES, now=None):
    """Return up to `limit` Candidate objects.

    With a genre: TMDb discover (popular movies of that genre, released,
    with a minimum vote count that relaxes if results are thin).
    Without one: this week's trending movies.
    """
    now = now or datetime.now().astimezone()
    today = now.date().isoformat()

    if genre:
        genre_id = GENRES.get(genre)
        if genre_id is None:
            raise MovieError(f"Unknown genre '{genre}'.")
        candidates = []
        # Relax the quality filter until we have enough usable results.
        for min_votes in (300, 100, 0):
            data = await _tmdb_get(api_key, "/discover/movie", {
                "with_genres": genre_id,
                "sort_by": "popularity.desc",
                "vote_count.gte": min_votes,
                "include_adult": "false",
                "region": "US",
                "page": 1,
            })
            candidates = []
            seen = set()
            for entry in data.get("results", []):
                if not entry.get("id") or entry["id"] in seen:
                    continue
                # Movie night = something watchable now, not upcoming.
                rel = entry.get("release_date") or ""
                if rel and rel > today:
                    continue
                cand = _normalize_candidate(entry)
                if cand:
                    seen.add(entry["id"])
                    candidates.append(cand)
                if len(candidates) >= limit:
                    break
            if len(candidates) >= min(5, limit):
                break
        if not candidates:
            raise MovieError(f"No suitable {genre} movies found — try a different genre.")
        return candidates[:limit]

    # No genre: trending this week.
    data = await _tmdb_get(api_key, "/trending/movie/week", {"page": 1})
    candidates = []
    for entry in data.get("results", []):
        if not entry.get("id"):
            continue
        if (entry.get("vote_count") or 0) < 50:
            continue
        cand = _normalize_candidate(entry)
        if cand:
            candidates.append(cand)
        if len(candidates) >= limit:
            break
    if not candidates:
        # Fall back to unfiltered trending rather than failing.
        for entry in data.get("results", []):
            cand = _normalize_candidate(entry)
            if cand:
                candidates.append(cand)
            if len(candidates) >= limit:
                break
    if not candidates:
        raise MovieError("TMDb returned no trending movies right now — try again later.")
    return candidates


async def fetch_extras(api_key, candidate):
    """Fetch runtime, poster and trailer link for a candidate (best effort).

    Details and videos are independent, so fetch them concurrently:
    the winner announcement appears in roughly one round-trip instead of two.
    """
    info = {"runtime": None, "poster": None, "trailer": None}
    details_res, videos_res = await asyncio.gather(
        _tmdb_get(api_key, f"/movie/{candidate.tmdb_id}"),
        _tmdb_get(api_key, f"/movie/{candidate.tmdb_id}/videos"),
        return_exceptions=True,
    )
    if isinstance(details_res, MovieError):
        log.warning("TMDb details failed for %s: %s", candidate.title, details_res)
    elif isinstance(details_res, Exception):
        log.warning("TMDb details failed for %s: %s", candidate.title, details_res)
    else:
        info["runtime"] = details_res.get("runtime")
        poster = details_res.get("poster_path")
        if poster:
            info["poster"] = TMDB_IMG + poster
    if isinstance(videos_res, Exception):
        log.warning("TMDb videos failed for %s: %s", candidate.title, videos_res)
        return info
    videos = videos_res
    yt = [v for v in videos.get("results", [])
          if v.get("site") == "YouTube" and v.get("type")]
    # Prefer an official Trailer, then Teaser/Clip, then anything.
    for kind in ("Trailer", "Teaser", "Clip", "Featurette"):
        match = next((v for v in yt if v["type"] == kind), None)
        if match:
            info["trailer"] = f"https://www.youtube.com/watch?v={match['key']}"
            break
    if not info["trailer"] and yt:
        info["trailer"] = f"https://www.youtube.com/watch?v={yt[0]['key']}"
    return info


# ---------------------------------------------------------------------------
# "When" parsing (pure logic — unit tested)
# ---------------------------------------------------------------------------
_WEEKDAYS = {
    "monday": 0, "mon": 0,
    "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
    "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}


def _next_weekday(now, weekday, hour, minute):
    """Next occurrence of `weekday` at hour:minute (today if still future)."""
    delta = (weekday - now.weekday()) % 7
    candidate = (now + timedelta(days=delta)).replace(hour=hour, minute=minute,
                                                      second=0, microsecond=0)
    if delta == 0 and candidate <= now:
        candidate += timedelta(days=7)
    return candidate


def parse_when(text, now):
    """Parse a free-form 'when' string into an aware datetime in `now`'s tz.

    Supports: today / tomorrow / weekday names (mon..sunday, full or 3-letter,
    optional 'next'/'this' prefix) / ISO dates (YYYY-MM-DD), combined with
    times like '9pm', '9:30pm', '21:00', 'noon', 'midnight', or a bare hour
    (1-12 is read as PM — movie night convention; 13-23 as 24h). No time
    defaults to 20:00. Raises MovieError on garbage or past times.
    """
    if not text or not text.strip():
        raise MovieError("Give me a time, e.g. 'Friday 9pm' or '2026-12-19 21:00'.")
    s = text.lower().strip()
    s = re.sub(r"[.,;]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    # Strip filler words that carry no time meaning.
    s = re.sub(r"\b(at|on|in|the|of)\b", " ", s)
    s = re.sub(r"\s+", " ", s).strip()

    # --- time -------------------------------------------------------------
    hour = minute = None
    m = re.search(r"\b(\d{1,2}):(\d{2})\s*(am|pm)?\b", s)
    m_pm = re.search(r"\b(\d{1,2})\s*(am|pm)\b", s)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        if m.group(3) == "pm" and hour < 12:
            hour += 12
        elif m.group(3) == "am" and hour == 12:
            hour = 0
    elif m_pm:
        hour = int(m_pm.group(1))
        if m_pm.group(2) == "pm" and hour < 12:
            hour += 12
        elif m_pm.group(2) == "am" and hour == 12:
            hour = 0
        minute = 0
    elif re.search(r"\bnoon\b", s):
        hour, minute = 12, 0
    elif re.search(r"\bmidnight\b", s):
        hour, minute = 0, 0
    else:
        # Bare hour (no am/pm): 13-23 is unambiguous 24h; 1-12 reads as PM
        # (12 stays 12 = noon, not 24).
        bare = re.search(r"(?<!\d)(\d{1,2})(?!\d)", s)
        if bare and not re.search(r"\b\d{4}-\d{1,2}-\d{1,2}\b", s):
            val = int(bare.group(1))
            if 13 <= val <= 23:
                hour, minute = val, 0
            elif 1 <= val <= 12:
                hour, minute = (12 if val == 12 else val + 12), 0
    if hour is None:
        hour = DEFAULT_WATCH_HOUR
        minute = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise MovieError(f"That time doesn't make sense ('{text}'). Try 'Friday 9pm'.")

    # --- date -------------------------------------------------------------
    iso = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", s)
    has_tomorrow = bool(re.search(r"\btomorrow\b", s))
    if iso:
        try:
            day = datetime(int(iso.group(1)), int(iso.group(2)), int(iso.group(3))).date()
        except ValueError:
            raise MovieError(f"'{iso.group(0)}' isn't a real date.") from None
    elif has_tomorrow:
        day = (now + timedelta(days=1)).date()
    else:
        weekday = None
        for name, idx in _WEEKDAYS.items():
            if re.search(rf"\b{name}\b", s):
                weekday = idx
                break
        if weekday is not None:
            # Weekday names always resolve to a FUTURE occurrence.
            return _next_weekday(now, weekday, hour, minute)
        # No date word at all: today (rolled to tomorrow below if the time
        # has already passed).
        day = now.date()

    result = datetime(day.year, day.month, day.day, hour, minute, tzinfo=now.tzinfo)
    if result <= now:
        if iso:
            raise MovieError(
                "That date is in the past — pick a future one (e.g. 'Friday 9pm')."
            )
        # 'today <passed time>' or a bare time: assume they meant tomorrow.
        result += timedelta(days=1)
    if (result - now) > timedelta(days=400):
        raise MovieError("That's too far in the future.")
    return result


def suggest_default_when(now):
    """Pre-filled suggestion for the scheduling modal: next Friday 8 PM."""
    return _next_weekday(now, 4, DEFAULT_WATCH_HOUR, 0).strftime("%A %I:%M %p").lower()


# ---------------------------------------------------------------------------
# Vote state
# ---------------------------------------------------------------------------
COLOR_VOTE = discord.Color(0xA855F7)  # purple
COLOR_WINNER = discord.Color(0xF59E0B)  # amber


@dataclass
class MovieVote:
    guild_id: int
    channel_id: int
    started_by: int
    started_by_name: str
    genre: str | None
    candidates: list
    votes: dict = field(default_factory=dict)  # user_id -> candidate index
    message: object = None                      # discord.Message with buttons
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

    Most votes wins; ties break toward the more popular movie (TMDb
    popularity), then the earlier candidate.
    """
    if not vote.votes:
        return None
    counts = vote.counts()
    best = max(counts)
    tied = [i for i, c in enumerate(counts) if c == best]
    if len(tied) == 1:
        return tied[0]
    return min(tied, key=lambda i: (-vote.candidates[i].popularity, i))


def _ts(dt):
    """Discord timestamp markup for a datetime."""
    return f"<t:{int(dt.timestamp())}:F>"


def build_vote_embed(vote):
    """The vote message embed: numbered candidates with live counts."""
    counts = vote.counts()
    lines = []
    for i, cand in enumerate(vote.candidates):
        rating = f" ★{cand.rating}" if cand.rating else ""
        year = f" ({cand.year})" if cand.year else ""
        n = counts[i]
        vote_str = f" — {n} vote{'s' if n != 1 else ''}" if n else ""
        lines.append(f"{i + 1}. **{cand.title}**{year}{rating}{vote_str}")
    genre = vote.genre or "trending picks"
    embed = discord.Embed(
        title="\U0001f3ac Movie Night Vote",
        color=COLOR_VOTE,
        description=(
            f"Genre: **{genre}** — pick your favorite and click its number "
            f"below (click again to retract).\n\n" + "\n".join(lines)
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
    genre = vote.genre or "trending picks"
    desc = winner.overview or "No synopsis available."
    embed = discord.Embed(
        title=f"\U0001f3c6 {winner.title}" + (f" ({winner.year})" if winner.year else ""),
        url=winner.url,
        color=COLOR_WINNER,
        description=desc[:1000],
    )
    fields = []
    if winner.rating:
        fields.append(("\u2b50 Rating", f"{winner.rating}/10", True))
    if extras.get("runtime"):
        mins = int(extras["runtime"])
        fields.append(("\u23f1 Runtime", f"{mins // 60}h {mins % 60:02d}m", True))
    fields.append(("\U0001f5f3 Votes", f"{counts[_idx_of(vote, winner)]}", True))
    for name, value, inline in fields:
        embed.add_field(name=name, value=value, inline=inline)
    links = [f"[TMDb page]({winner.url})"]
    if extras.get("trailer"):
        links.append(f"[\u25b6\ufe0f Trailer]({extras['trailer']})")
    embed.add_field(name="\U0001f517 Links", value=" · ".join(links), inline=False)
    if extras.get("poster"):
        embed.set_thumbnail(url=extras["poster"])
    embed.set_footer(text=f"Movie night vote · {genre} · winner with "
                          f"{vote.total_votes()} vote(s) cast")
    return embed


def _idx_of(vote, candidate):
    for i, c in enumerate(vote.candidates):
        if c.tmdb_id == candidate.tmdb_id:
            return i
    return 0


# ---------------------------------------------------------------------------
# Views: vote buttons + winner scheduling
# ---------------------------------------------------------------------------
def _keycap(n):
    """Unicode keycap emoji for button labels (1-9)."""
    return f"{n}\ufe0f\u20e3"


class VoteView(discord.ui.View):
    """Numbered vote buttons + an early-end button for the vote starter/admin."""

    def __init__(self, bot, vote):
        super().__init__(timeout=None)  # lifetime managed by the bot, not a timeout
        self.bot = bot
        self.vote = vote
        for i in range(len(vote.candidates)):
            btn = discord.ui.Button(
                emoji=_keycap(i + 1),
                style=discord.ButtonStyle.secondary,
                custom_id=f"mvn:v:{i}",
            )
            btn.callback = self._make_vote_cb(i)
            self.add_item(btn)
        end_btn = discord.ui.Button(
            emoji="\u23f9\ufe0f",
            style=discord.ButtonStyle.danger,
            label="End vote",
            custom_id="mvn:end",
        )
        end_btn.callback = self._end_cb
        self.add_item(end_btn)

    def _make_vote_cb(self, index):
        async def vote_cb(interaction):
            if interaction.guild is None:
                await interaction.response.send_message(
                    "This vote can only be used in a server.", ephemeral=True)
                return
            vote = self.bot.movie_votes.get(interaction.guild.id)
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
        if interaction.guild is None:
            await interaction.response.send_message(
                "This vote can only be used in a server.", ephemeral=True)
            return
        vote = self.bot.movie_votes.get(interaction.guild.id)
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
        await self.bot._end_vote(vote)


class WhenModal(discord.ui.Modal):
    """Asks for the watch-night time and schedules the Discord event."""

    def __init__(self, bot, guild_id, title, genre, extras, started_by,
                 suggested):
        super().__init__(title="Schedule watch night",
                           custom_id=f"mvn_when:{guild_id}")
        self.bot = bot
        self.guild_id = guild_id
        self.title = title
        self.genre = genre
        self.extras = extras
        self.started_by = started_by
        # 2.6+ pattern: a Label wraps the input (TextInput(label=...) is deprecated).
        text_input = discord.ui.TextInput(
            custom_id="when",
            style=discord.TextStyle.short,
            placeholder="Friday 9pm · tomorrow 21:00 · 2026-12-19 21:00",
            default=suggested,
            required=True,
            max_length=100,
        )
        self.add_item(discord.ui.Label(
            text="When's the watch night?",
            component=text_input,
        ))

    async def on_submit(self, interaction):
        # The input may sit directly under the modal or wrapped in a Label.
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
        except MovieError as exc:
            await interaction.response.send_message(f"\u26a0\ufe0f {exc}", ephemeral=True)
            return

        # Anchor the event: scheduler's voice channel, else first VC, else
        # fall back to an external event pointing at the TMDb page.
        vc = None
        member_voice = interaction.user.voice
        if member_voice and member_voice.channel:
            vc = member_voice.channel
        elif guild.voice_channels:
            vc = guild.voice_channels[0]

        runtime = self.extras.get("runtime")
        end = when + timedelta(minutes=int(runtime) + 15) if runtime else when + timedelta(hours=3)

        await interaction.response.defer(ephemeral=True)
        try:
            if vc is not None:
                event = await guild.create_scheduled_event(
                    name=f"\U0001f3ac {self.title}"[:100],
                    start_time=when,
                    end_time=end,
                    entity_type=discord.EntityType.voice,
                    channel=vc,
                    privacy_level=discord.PrivacyLevel.guild_only,
                    description=(f"Watch party: {self.title} · won the movie night vote."),
                )
            else:
                event = await guild.create_scheduled_event(
                    name=f"\U0001f3ac {self.title}"[:100],
                    start_time=when,
                    end_time=end,
                    entity_type=discord.EntityType.external,
                    location="https://discord.com",
                    privacy_level=discord.PrivacyLevel.guild_only,
                    description="Watch party via screen share — won the movie night vote.",
                )
        except discord.Forbidden:
            await interaction.followup.send(
                "\u26a0\ufe0f I'm missing the **Create Events** permission. "
                "Re-invite the bot with the updated permissions link in README.md.",
                ephemeral=True)
            return
        except Exception as exc:
            log.error("Failed to create scheduled event: %s", exc, exc_info=True)
            await interaction.followup.send(
                "\u26a0\ufe0f Couldn't schedule the event — check the bot's console.",
                ephemeral=True)
            return

        await interaction.followup.send(
            f"\U0001f4c5 **{self.title}** is scheduled for {_ts(when)} "
            f"(<t:{int(when.timestamp())}:R>). Members can hit **Interested** on "
            f"the event and Discord will ping them when it starts.",
            ephemeral=True)


class WinnerView(discord.ui.View):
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
            label="Schedule watch night",
            custom_id="mvn:schedule",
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
                "can schedule the watch night.", ephemeral=True)
            return
        # Compute the suggestion at click time so it always reflects the
        # current day (a value captured at post time could already be stale).
        suggested = suggest_default_when(datetime.now().astimezone())
        modal = WhenModal(self.bot, vote.guild_id, self.winner.title,
                          vote.genre, self.extras, vote.started_by,
                          suggested)
        await interaction.response.send_modal(modal)
