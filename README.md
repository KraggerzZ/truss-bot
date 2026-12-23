# Epic Games Free Game Bot + Music 🎮🎵

A free, open-source Discord bot that does two things:

- **Free game alerts** — keeps your server posted on the latest **free games**
  from the Epic Games Store. Every time a new one drops, it posts a polished
  update — game image, title, claim window, and a link straight to the store page.
- **Music streaming** — plays music from **song searches** (e.g.
  `/play drake headlines`), **YouTube links** (videos or playlists),
  **Spotify links** (tracks, albums, playlists, `spotify.link` short links, and
  `spotify:` URIs, matched accurately on YouTube), or **live internet radio**
  (`/radio`, `/radio_search`) in a voice channel.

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
- **Playback controls** — `/pause`, `/resume`, `/skip` (anyone can skip at any time, even while loading), `/stop`, `/queue`
- **Spotify → YouTube matching** — Spotify doesn't allow bots to stream its own DRM-protected
  audio, so the bot reads track/album/playlist metadata (title, artists, duration, artwork) from
  Spotify's public endpoints and scores the top YouTube search results to play the matching
  official audio/video
- **Playlists** — YouTube and Spotify playlists/albums are queued whole (capped at 100 tracks per paste)
- The bot leaves the voice channel automatically when the queue runs out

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
https://discord.com/oauth2/authorize?client_id=<APPLICATION_ID>&scope=bot&permissions=3197952
```

`permissions=3197952` grants exactly what the bot needs: View Channels, Send
Messages, Attach Files, and Embed Links (free games), plus **Connect** and
**Speak** (music).

> If the bot is already in your server, open this link again and re-authorize —
> Discord will update the bot's permissions to include voice access.

### 3. Install ffmpeg (required for music)

Music playback decodes audio with ffmpeg:

- Arch / CachyOS: `sudo pacman -S ffmpeg`
- Debian / Ubuntu: `sudo apt install ffmpeg`
- macOS: `brew install ffmpeg`

If ffmpeg is not on your PATH, set `FFMPEG_PATH` in `.env`. Free-game features
work without ffmpeg; only music needs it.

### 4. Run the bot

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

### 5. Set your bot's token

Copy `.env.example` to `.env` and fill in your token:

```bash
cp .env.example .env
nano .env   # set DISCORD_TOKEN=...
```

### 6. (Optional) Pick the announcement channel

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
| `EPIC_LOCALE`    | `en-US`        | Store locale.                                           |
| `EPIC_COUNTRY`   | `US`           | Store country (US gives the most complete list).        |
| `FFMPEG_PATH`    | auto-detected  | Path to the ffmpeg binary (only if it's not on PATH).   |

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