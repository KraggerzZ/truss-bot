# Truss Bot — Free Games + Music + Movie Night 🎮🎵🎬

A free, open-source Discord bot for gaming and movie-night servers:

- **Free game alerts** — keeps your server posted on the latest **free games**
  from the Epic Games Store. Every time a new one drops, it posts a polished
  update — game image, title, claim window, and a link straight to the store page.
- **Music streaming** — plays music from **song searches** (e.g.
  `/play drake headlines`), **YouTube links** (videos or playlists),
  **Spotify links** (tracks, albums, playlists, `spotify.link` short links, and
  `spotify:` URIs, matched accurately on YouTube), or **live internet radio**
  (`/radio`, `/radio_search`) in a voice channel.
- **Movie night** — `/movienight` pulls movie candidates from TMDb (by genre or
  trending), runs a button vote, announces the winner with poster/trailer, and
  schedules the watch party as a native Discord event everyone can RSVP to.
- **Game night** — `/gamenight` helps members pick a game to play together:
  co-op, party, surprise, or free browser-game modes, the same button voting
  and Discord-event scheduling as movie night. Browser mode needs no API key.
- **Game torrents** — `/torrent <game>` searches The Pirate Bay and replies
  (visible only to you) with up to two validated magnet links — filtered by
  seeder health, ranked by relevance. No API key needed.

- 100% free to use and build
- No API keys, no paid services — Epic's public store API, YouTube via yt-dlp,
  Spotify's public embed/OpenGraph/oEmbed endpoints, and the Radio Browser directory
- Automatic announcements + slash commands for lookups and playback

## Features

### Free games

- **Auto-announce** — posts the current free game(s) when they change (checks hourly)
- **Polished embeds** — game image, title, claim window (UTC), and a link to the store page
- **Upcoming game teaser** — shows the next free game and when it drops
- **Multiple servers** — announces in every server the bot is in

### Music

- **`/play <query>`** — search by song name (e.g. `/play drake headlines`), or queue and play a YouTube video/playlist or a Spotify track, album, or playlist
- **`/radio <query> [country]`** — search and immediately play a live internet radio station (with a dropdown to switch to other matches)
- **`/radio_search <query> [country]`** — browse up to 10 matching live radio stations and pick one from an interactive dropdown menu
- **Queue playback** — tracks play in order, with a "Now playing" embed (art, requester, duration)
- **Fast starts** — upcoming tracks are pre-downloaded in the background while the current song plays, so the next track begins almost instantly; `/play` acknowledges immediately instead of waiting on downloads
- **Playback controls** — `/pause`, `/resume`, `/skip` (anyone can skip at any time, even while loading), `/stop`, `/queue`
- **Spotify → YouTube matching** — Spotify doesn't allow bots to stream its own DRM-protected
  audio, so the bot reads track/album/playlist metadata (title, artists, duration, artwork) from
  Spotify's public endpoints and scores the top YouTube search results to play the matching
  official audio/video
- **Playlists** — YouTube and Spotify playlists/albums are queued whole (capped at 100 tracks per paste)
- The bot lingers in the voice channel for ~5 minutes after the queue runs out (in case you
  queue something new), then leaves. Configurable via `VOICE_LINGER_SECONDS` in `.env`
  (0 = leave immediately). `/stop` always leaves at once.
- If no one is in the voice channel anymore, the bot stops and leaves after
  ~5 minutes (`VOICE_EMPTY_SECONDS`), even while a track or radio station
  is still playing — the clock starts when the channel becomes empty and
  resets if someone rejoins.

### Movie night

- **`/movienight start`** — start a vote: optionally pick a genre (Action, Comedy, Horror,
  …), or leave it empty for this week's trending picks. The bot fetches up to 8 candidates
  from TMDb and posts them as numbered buttons.
- **Button voting** — click a number to vote, click again to retract. Live counts update on
  the vote message. Voting auto-closes after 24 hours by default (set 1–72 with the `hours`
  option), or end early with `/movienight cancel`.
- **Winner announcement** — the winning movie gets a polished embed: synopsis, rating,
  runtime, poster, TMDb page, and a trailer link.
- **Schedule the watch party** — one click on **Schedule watch night** opens a form
  (pre-filled with the next Friday 8 PM, accepts things like "Friday 9pm" or "2026-12-19
  21:00") and creates a Discord Scheduled Event in your server that members can RSVP to.
  The bot needs the **Create Events** permission (included in the invite link below).

### Game night

- **`/gamenight start`** — start a vote in one of four modes:
  - **coop** — highly-rated co-op games from RAWG (optionally filtered by genre)
  - **party** — party / local-multiplayer games from RAWG
  - **browser** — free games that run in a browser with no downloads (Among Us,
    Codenames, Gartic Phone, Skribbl.io, Krunker, and more). Needs no API key.
  - **surprise** — top-rated picks across genres when nobody wants to steer
- **Button voting** — same as movie night: click a number to vote, click again
  to retract, auto-closes after 24 hours (set 1–72 with `hours`), or end early
  with `/gamenight cancel`.
- **Winner announcement** — cover art, RAWG rating, tags, platforms, and links
  (RAWG page / official site; a direct play link for browser games).
- **Schedule game night** — one click creates a Discord Scheduled Event, same
  form as movie night.
- Co-op/party/surprise modes need a free RAWG API key (`RAWG_API_KEY` in `.env`,
  instant at <https://rawg.io/apidocs>). Browser mode works without any key.

### Game torrents

- **`/torrent <game>`** — searches The Pirate Bay through the public, keyless
  [apibay.org](https://apibay.org) JSON API and replies **ephemerally**: only
  you see the results. When apibay is unreachable (its Cloudflare blocks some
  datacenter IPs), it falls back to the canonical **FitGirl** and **DODI**
  repack sites, whose own post pages supply the magnet links.
- **Safe by construction** — every result is a magnet link built from a
  validated 40-character info hash (never a scraped download page or a random
  `.exe`). Only the Games category tree is searched, only torrents with at
  least 5 seeders are offered (repack-site hits carry the repacker's name as
  their trust signal), and duplicates (same info hash) are collapsed.
- **Ranked, not dumped** — exact phrase matches outrank partial ones, known
  repack groups (FitGirl, DODI, GGOy, CODEX, …) get a trust bonus, and
  update-only torrents are demoted unless you ask for an update. You get the
  best match plus at most one genuinely relevant mirror.
- **Cached** — identical queries within 10 minutes are served from cache, so
  repeated searches don't hammer the API.
- Paste a magnet into qBittorrent, Transmission, or any torrent client. It's
  peer-to-peer: only run files from uploaders you trust.
- Tweaks (seeder floor, result cap) are constants at the top of
  `game_torrents.py`.

## Setup

### 1. Create the Discord bot application

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications).
2. Click **New Application** and give it a name (e.g. "Epic Games Bot").
3. In the left sidebar, go to **Bot**.
4. Click **Reset Token** and **copy the token** (this is your `DISCORD_TOKEN`).
5. Under **Privileged Gateway Intents**, you do not need any extra intents for
   this bot (slash commands and voice work with the defaults).

> Keep the token private. Anyone with it can control the bot.

### 2. Generate the invite link

Copy this URL and replace `<APPLICATION_ID>` with your application's ID
(you'll find it under **General Information** in the Developer Portal):

```
https://discord.com/oauth2/authorize?client_id=<APPLICATION_ID>&scope=bot&permissions=17592189242368
```

`permissions=17592189242368` grants exactly what the bot needs: View Channels, Send
Messages, Attach Files, and Embed Links (free games), **Connect** and **Speak** (music),
plus **Create Scheduled Events** (movie-night watch parties).

> If the bot is already in your server, open this link again and re-authorize —
> Discord will update the bot's permissions (this also picks up voice access if you
> upgraded from an older invite link).

### 3. Install ffmpeg (required for music)

Music playback decodes audio with ffmpeg:

- Arch / CachyOS: `sudo pacman -S ffmpeg`
- Debian / Ubuntu: `sudo apt install ffmpeg`
- macOS: `brew install ffmpeg`

If ffmpeg is not on your PATH, set `FFMPEG_PATH` in `.env`. Free-game features
work without ffmpeg; only music needs it.

### 4. Get a free TMDb API key (movie night)

`/movienight` pulls movie data from [TMDb](https://www.themoviedb.org), which
has a free tier:

1. Create a free account at [themoviedb.org](https://www.themoviedb.org).
2. Request a key at [themoviedb.org/settings/api](https://www.themoviedb.org/settings/api)
   (choose the **Developer** role — approval is instant).
3. Copy either the **API Key (v3 auth)** (32-character) or the **API Read Access
   Token (v4)** (long, starts with `eyJ`) — the bot accepts both — and add it to
   your `.env`:

```bash
TMDB_API_KEY=*** key>
```

Everything except `/movienight` works without this key; the bot logs a warning
at startup and `/movienight start` explains what's missing.

### 5. Run the bot

From this folder:

```bash
./start.sh
```

`start.sh` creates a virtual environment on first run and installs the
dependencies for you. If you prefer to do it manually:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 bot.py
```

By default the bot runs continuously and checks for a new free game every
hour, posting as soon as one appears. If you'd rather not keep it running,
use the `--once` flag to check once, post the new free game only if it
changed, and then exit:

```bash
python3 bot.py --once
```

With `--once` you can just run it once a week — free games rotate roughly
weekly and each one is claimable for about 7 days — so it will announce the
new game with plenty of time to claim it.

> **Music needs the bot process running** — i.e. the machine hosting the bot
> must be on. `--once` mode only checks free games and exits, so music does
> not work in that mode.

#### Run it as a service (survives reboots)

The bot's always-on home is the **VM**: `deploy/setup-vm.sh` installs a
system-level systemd unit there, so it starts at boot and restarts on failure:

```bash
# on the VM (ssh in):
sudo systemctl status truss-bot     # check it
sudo systemctl restart truss-bot    # restart after code changes
journalctl -u truss-bot -f          # follow logs
```

The VM keeps its own checkout and `.env`, so after merging to `main` on
GitHub, update it with `git pull` followed by the restart above.

This rig also has a systemd **user** unit (`~/.config/systemd/user/truss-bot.service`)
for local runs; it is left **disabled** on purpose — two instances sharing the
token would double-post announcements. To run it here anyway:
`systemctl --user enable --now truss-bot`, plus `loginctl enable-linger $USER`
if you want it at boot without a login session.

### 6. Set your bot's token

Copy `.env.example` to `.env` and fill in your token:

```bash
cp .env.example .env
nano .env   # set DISCORD_TOKEN=...
```

### 7. (Optional) Pick the announcement channel

The bot posts to the first text channel it can send to by default. To set a
specific channel, in Discord run:

```
/set_channel <channel>
```

(e.g. `/set_channel announcements`). This only works for admins.

## Music details

### Commands

| Command                  | What it does                                              |
| ------------------------ | --------------------------------------------------------- |
| `/play <query>`          | Play a song by name (e.g. `drake headlines`), YouTube video/playlist, or Spotify link |
| `/radio <query> [country]` | Search and play a live radio station (optional country filter like `UK`, `US`) |
| `/radio_search <query> [country]` | Browse live radio stations and pick one from a dropdown menu |
| `/queue`                 | Show the current track and what's up next                 |
| `/pause` / `/resume`     | Pause / resume playback                                   |
| `/skip`                  | Skip the current track (anyone can skip anytime, even while loading) |
| `/stop`                  | Stop, clear the queue, leave the voice channel            |

### How it works

- **Plain-text song searches** — inputs like `/play drake headlines` search
  YouTube (`ytsearch5:`) and score the top results by title/artist coverage,
  duration sanity checks, official audio/channel signals, and variant filtering
  (avoiding slowed/reverb, covers, Shorts, and livestreams unless requested).
- **YouTube links** — yt-dlp downloads the audio to a temporary local file
  (Google's CDN rejects direct stream URLs fetched by other tools with a 403),
  ffmpeg decodes it, and discord.py streams it to the voice channel. The file
  is deleted as soon as the track finishes.
- **Spotify links (tracks, albums, playlists)** — the bot reads track titles,
  artists, durations, and artwork from Spotify's public embed endpoint (with
  OpenGraph and oEmbed fallbacks — no account or API key needed), then searches
  YouTube and scores the top results by artist, title, duration, and official
  audio/channel signals to pick the right video. Album and playlist tracks are
  matched lazily as each song comes up in the queue (Spotify embeds expose up
  to 100 tracks per album/playlist).
- **Live radio stations (`/radio`, `/radio_search`)** — searches the free,
  open-source [Radio Browser](https://www.radio-browser.info/) directory (no
  API key required) by station name and, when few name matches are found, by
  genre/tag. Audio streams directly into `ffmpeg` with automatic reconnection
  (no temporary files on disk). Tuning into another station while radio is
  already playing switches immediately; queueing a song while live radio is on
  adds it to the queue so you can `/skip` when ready.
- Each server has its own independent queue; the "Now playing" messages are
  posted in the channel where you used `/play`.

### Notes & limitations

- Music works only while the bot process is running (your computer on).
- Spotify streams always play as the YouTube match — Spotify's own audio cannot
  be streamed directly by bots (streams are DRM-encrypted and the Web API does
  not expose full-track audio). This is a platform limit, not a bug in this bot.
- Some YouTube videos (age-restricted, region-locked, or private) can't be
  extracted; the bot posts an error and skips to the next track.
- If you later host the bot on a VPS: YouTube often blocks audio extraction
  from datacenter IP ranges ("sign in to confirm you're not a bot"). Home /
  residential connections are the most reliable.

## Configuration

All configuration lives in `.env` (copy from `.env.example`):

| Variable         | Default        | Description                                             |
| ---------------- | -------------- | ------------------------------------------------------- |
| `DISCORD_TOKEN`  | —              | **Required.** Your bot token.                           |
| `TMDB_API_KEY`   | —              | **Required for `/movienight`.** Free TMDb v3 API key (see setup step 4). |
| `EPIC_LOCALE`    | `en-US`        | Store locale.                                           |
| `EPIC_COUNTRY`   | `US`           | Store country (US gives the most complete list).        |
| `FFMPEG_PATH`    | auto-detected  | Path to the ffmpeg binary (only if it's not on PATH).   |
| `VOICE_LINGER_SECONDS` | `300`   | How long the bot stays in voice after the queue empties (0 = leave at once). |
| `VOICE_EMPTY_SECONDS`   | `300`   | How long the bot keeps playing with no non-bot listeners before leaving. |

Runtime settings (announcement channel, last announced games) are saved to
`bot_config.json` automatically.

## How it works (free games)

The bot queries Epic's public free-games feed:

```
https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions?locale=en-US&country=US&allowCountries=US
```

It parses `data.Catalog.searchStore.elements`, distinguishing **currently free**
games (active promotional offer) from **upcoming** ones, then builds Discord
embeds. Store links are built from each game's `productSlug`.

## Troubleshooting

- **Bot won't start — "DISCORD_TOKEN is not set"** — you didn't create/fill
  `.env`.
- **Commands don't appear** — slash commands sync on join; try `/` and type a
  few characters, or re-invite the bot. Give it a moment.
- **No image on an embed** — some games have no promotional image; the bot
  falls back to a text-only embed.
- **Announcements not posting** — make sure the bot has permission to send
  messages in the target channel, or set the channel with `/set_channel`.
- **`/play` says "re-invite me"** — the bot lacks Connect/Speak permission in
  your server; re-invite with the link from step 2.
- **Music fails or no sound** — check ffmpeg is installed; the bot logs a
  warning at startup if it can't find it.
- **"Join a voice channel first"** — you must be in a voice channel when using
  `/play`.
- **A track gets skipped with an error** — the video may be private,
  age-restricted, or region-locked, or a Spotify link may be an unsupported type
  (such as an artist or podcast episode link rather than a track, album, or
  playlist).
- **`/movienight start` says it needs a TMDb API key** — add `TMDB_API_KEY` to
  `.env` (setup step 4) and restart the bot.
- **The "Schedule watch night" button fails** — the bot lacks the Create Events
  permission; re-authorize with the invite link from step 2.

## Running it on another machine (optional)

Copy this folder (or push it to GitHub and clone it elsewhere) to any machine
with Python 3.10+ and ffmpeg, then:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # then set DISCORD_TOKEN
./start.sh
```

Note: `.env` and `bot_config.json` are gitignored — copy your token over
manually.

## Legal / credits

- Built with [discord.py](https://discord.py/), [aiohttp](https://aiohttp.org/),
  and [yt-dlp](https://github.com/yt-dlp/yt-dlp).
- Free game data is retrieved from Epic Games' public store API.
- Spotify metadata is retrieved from Spotify's public embed, OpenGraph, and oEmbed endpoints.
- Live radio station search is powered by the [Radio Browser](https://www.radio-browser.info/) API.
- Movie data is retrieved from [TMDb](https://www.themoviedb.org/) via its free API
  (this product uses the TMDb API but is not endorsed or certified by TMDb).
