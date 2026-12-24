<div align="center">
  <img src="assets/banner.png" alt="AnimeDekho Bot — Automated Telegram anime publishing engine" width="100%">

  <br>

  # ⛩️ AnimeDekho Bot

  **Automated anime publishing &amp; multi-source delivery engine for Telegram.**
  <br>
  Discover releases across 10 providers, unlock cloud &amp; HLS streams, extract ZIP-wrapped MKVs, generate branded 1280×720 cards, and keep channel libraries organized in one place.

  <p>
    <a href="https://python.org"><img src="https://img.shields.io/badge/Python-3.10%E2%80%933.12-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.10-3.12"></a>
    <a href="https://github.com/TgbotWorld/animedekho-bot"><img src="https://img.shields.io/badge/WZGram-MTProto-26A5E4?style=for-the-badge&logo=telegram&logoColor=white" alt="WZGram MTProto"></a>
    <a href="https://mongodb.com"><img src="https://img.shields.io/badge/MongoDB-Motor-47A248?style=for-the-badge&logo=mongodb&logoColor=white" alt="MongoDB Motor"></a>
    <a href="https://github.com/TgbotWorld/animedekho-bot/pkgs/container/animedekho-bot"><img src="https://img.shields.io/badge/Docker-GHCR-2496ED?style=for-the-badge&logo=docker&logoColor=white" alt="Docker GHCR"></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-7EE787?style=for-the-badge" alt="MIT License"></a>
  </p>

  <p>
    <a href="https://github.com/TgbotWorld/animedekho-bot/stargazers"><img src="https://img.shields.io/github/stars/TgbotWorld/animedekho-bot?style=flat-square&color=b48be8" alt="GitHub Stars"></a>
    <a href="https://github.com/TgbotWorld/animedekho-bot/network/members"><img src="https://img.shields.io/github/forks/TgbotWorld/animedekho-bot?style=flat-square&color=58a6ff" alt="GitHub Forks"></a>
    <a href="https://github.com/TgbotWorld/animedekho-bot/issues"><img src="https://img.shields.io/github/issues/TgbotWorld/animedekho-bot?style=flat-square&color=f78166" alt="GitHub Issues"></a>
    <a href="https://github.com/TgbotWorld/animedekho-bot/actions"><img src="https://img.shields.io/github/actions/workflow/status/TgbotWorld/animedekho-bot/docker-publish.yml?style=flat-square&label=GHCR%20Build" alt="GHCR Build"></a>
  </p>

  <p>
    <a href="#features"><b>Features</b></a> ·
    <a href="#sources--resolvers"><b>Sources</b></a> ·
    <a href="#thumbnail-studio"><b>Thumbnail Studio</b></a> ·
    <a href="#quick-start"><b>Quick Start</b></a> ·
    <a href="#configuration"><b>Configuration</b></a> ·
    <a href="#commands"><b>Commands</b></a> ·
    <a href="#architecture"><b>Architecture</b></a>
  </p>
</div>

<img src="assets/divider.png" width="100%" alt="">

## Features

AnimeDekho Bot turns a Telegram channel into a fully automated **anime streaming and archival platform**. It tracks airing titles, resolves healthy streams across 10 sources with live domain rotation, downloads and verifies media, builds branded album cards, and delivers uploads through your main bot or a swarm of quality-routed worker bots.

| Area | What you get |
|---|---|
| **Multi-source engine** | 10 providers with runtime source switching (`/source`), live domain rotation, mirror failover, health probes, and automatic benching |
| **Modern resolver stack** | Direct JSON APIs (`DeadBase`, `DGT v1`), `greenmotors` pure-HTTP decoding, HubCloud `TBOX` worker ZIP resolution, `animetoonhindi/zipper` multi-step bypass, pure-Python `JuicyCodes` HLS decryption, and Playwright/Xvfb gate unlock |
| **Media pipeline** | `N_m3u8DL-RE`, `aria2c`, and `FFmpeg` with multi-audio preservation, automatic ZIP-wrapped MKV extraction (`_maybe_unzip_download`), duration probing, and real-time job cancellation |
| **Channel library** | Single master album per series updated in place, dedicated per-series channel mapping, airing schedules, release monitoring, and optional `/linkgate` protection |
| **Unified `/connect` hub** | Interactive Telegram control center to wire dump/ForceSub/LinkGate channels, worker bots, userbot sessions, external APIs, proxy, and default source without editing files |
| **Rich UI &amp; branding** | WZGram native rich-message cards (with automatic HTML fallback for legacy Pyrogram), modern-only layouts, AniList/TMDB posters, and 1280×720 Aurora editorial thumbnails |
| **Scale &amp; ops** | Child worker bots with per-tier quality routing, optional MTProto proxy, Cloudflare Bypass API client, AI admin assistant, live logs, error diagnostics, and Docker Compose/GHCR auto-restart |

> **Why it stays reliable in production**
> - **Exact quality delivery** — requests for `480p`, `720p`, `1080p`, or `4K` stay isolated instead of silently substituting the wrong resolution. (On `4KHDHub`, high-bitrate `1080p` releases up to 2000 MB serve as the dedicated 4K tier and are labeled `4K` when `4K` is requested.)
> - **Healthy mirrors first** — bounded probes check real headers/bytes, skip DMCA decoys and HTML landing pages, cool down dead hosts, and try backup mirrors automatically.
> - **Zero clutter** — one master post per title updates in place; completed seasons can optionally trigger an `/endsticker` celebration.
> - **Cancellable jobs** — every single download and batch job exposes a live `🛑 Cancel` button scoped to the requester (or owner/admin).

<img src="assets/divider.png" width="100%" alt="">

## Sources &amp; Resolvers

The bot automatically discovers live origins at runtime ([`extractors/domains.py`](extractors/domains.py)), rejects parked/squatted mirrors, and remembers dead hosts via cooldown windows ([`extractors/reliability.py`](extractors/reliability.py)). You can override any origin via `<SOURCE>_BASE_URL` in `.env` or change the active default provider live with `/source <name>`.

| Provider | Tier / Specialty | Resolution Chain | Notes |
|---|---|---|---|
| **4KHDHub** *(default)* | High-bitrate multi-audio `1080p` / `4K`-tier | `4khdhub.lol` → `greenmotors` pure-HTTP decode → `HubDrive` unpack → `HubCloud` → R2 / Pixeldrain / **TBOX** (`/drive/zd/`) | Prefers `H.264` → `H.265` → `AV1` (≤ 2000 MB). Labeled `4K` when `4K` is requested. ZIP-wrapped MKVs extract automatically. |
| **AnimeDekho** | Official catalog &amp; DGT REST API | `/wp-json/dgt/v1/suggest` &amp; `/episodes` + `.dgt-card` parser (`/browse/`, `/series/`, `/movie/`) → `/watch` | `/watch` ad-gate unlocks automatically via Playwright + Xvfb when `DGT_GATE_BROWSER` is enabled. |
| **DeadToons** | Hindi &amp; multi-audio series/movies | `api.deadbase.host/api/v1/public/posts` JSON API → `/anime/{slug}/season/{s}/episode/{e}` → mirror unlock | Prioritizes `720p x265 10bit` when `720p` is requested; skips Telegram bot links. |
| **AnimeDubHindi** | Multi-audio direct files &amp; DDL | `animedubhindi.link` → `new.adhlinks.com/episode/...` → `HubCloud` / `FilePress` (`fpgo.xyz`) / `re.php` | Strict title &amp; season overlap matching. |
| **ToonWorld4All** | Hindi/multi-audio archive releases | `toonworld4all.me` → `archive.toonworld4all.me` (`window.__PROPS__`) → redirect unpack | Ranks `HubCloud` → `GDFlix` → `FilePress` → `MEGA`. |
| **RareAnimes** | Hindi dubbed series &amp; movies | `rareanimes.foo` → `animetoonhindi.com/zipper/` multi-step `#goBtn` bypass → `HubCloud` | Collects all mirrors per episode for automatic failover. |
| **TOONo** | Hindi/Tamil/Telugu streaming | `toono.app` → `?trembed=` → `argon.razorshell.space` → pure-Python **JuicyCodes** decoder | Resolves direct HLS master playlists (`1080p` / `720p` / `360p`). |
| **ToonFlix** | 4K-tier &amp; fast GDrive proxy | `toonflix.in` → entity-normalized `drive.toonflix.in` → `go.php` token → `workers.dev` proxy | Reserved for `4K` requests by default. |
| **AnimeDrive** | 4K-tier &amp; HubCloud mirrors | `animedrive.in` → `link.animedrive.in` → `/dl/` decode → `HubCloud` | `link.animedrive.in` is Cloudflare-gated; configure `CF_BYPASS_API_KEY` to clear challenges. |
| **ToonAnime** | Multi-audio fallback mirrors | `toonanime.*` | Known mirrors are currently parked/offline and auto-benched until live again. |

> **Manual URL resolution:** Owners can test or extract direct links from any supported site or shortener directly in chat with `/bypass <url>`.

<img src="assets/divider.png" width="100%" alt="">

## Thumbnail Studio

### Aurora Editorial Cards

Every series album receives a **1280×720** branded hero card featuring an ambient blurred backdrop, floating rounded poster artwork, bold responsive Montserrat typography, inline season/episode/audio metadata, a concise synopsis, and a single mint-accented action—plus a separate **320×180** Telegram-safe video preview thumbnail.

<div align="center">
  <img src="assets/thumb_showcase_redesign.jpg" alt="Aurora editorial anime thumbnail card (1280x720)" width="90%">
  <p><sub>1280×720 album card · proportional portrait artwork · customizable channel handle &amp; logo</sub></p>
</div>

| Element | Behavior |
|---|---|
| **Artwork** | Portrait posters stay uncropped with clean rounded corners; landscape art fills the canvas |
| **Backdrop** | Softly blurred source art, dark editorial scrim, subtle grain, and restrained mint glow |
| **Typography** | Bold Montserrat title with automatic wrapping and mobile-safe contrast |
| **Metadata** | Season, episode count, and audio tags rendered inline without boxed clutter |
| **Brand lockup** | Custom uploaded PNG/JPG logo (or generated monogram), channel handle, and watermark |
| **Exports** | 1280×720 JPEG album card + separate 320×180 video preview thumbnail |

```text
/thumbuser @YourChannel    Set the handle shown on generated cards and watermarks
/thumbuser clear           Revert to the bot username
/thumblogo                 Reply to a PNG/JPG image to install your logo
/thumblogo clear           Revert to the generated monogram
```

User upload thumbnails are managed separately via `/setthumb`, `/viewthumb`, and `/delthumb`. Set `AUTO_THUMB=off` in `.env` to disable auto-generated title cards.

<img src="assets/divider.png" width="100%" alt="">

## Quick Start

### 1. Docker Compose *(Recommended)*

**Prerequisites:** Docker with the Compose plugin, Telegram `API_ID` / `API_HASH` / `BOT_TOKEN`, and either MongoDB Atlas or the bundled local MongoDB profile.

```bash
git clone https://github.com/TgbotWorld/animedekho-bot.git
cd animedekho-bot
cp .env.example .env
# Fill in your required credentials in .env
docker compose up -d --build
```

The Compose stack launches both the **bot** (`FFmpeg`, `N_m3u8DL-RE`, `Playwright Chromium`, and `Xvfb` preinstalled) and the **VidStream API sidecar** on `127.0.0.1:4030` with `restart: always` and `network_mode: host`.

**Use prebuilt GHCR images (no local build):**

```bash
docker compose pull
docker compose up -d
```

- Bot image: `ghcr.io/tgbotworld/animedekho-bot:latest`
- Sidecar image: `ghcr.io/tgbotworld/animedekho-bot-vidstream-api:latest`

**Include local MongoDB 7:**

```bash
docker compose --profile mongo up -d --build
```

**Watch logs:**

```bash
docker compose logs -f bot
```

<details>
<summary><b>One-shot Ubuntu / EC2 installer</b></summary>
<br>

```bash
git clone https://github.com/TgbotWorld/animedekho-bot.git
cd animedekho-bot
bash setup.sh
```

Installs Docker, prompts interactively for Telegram/MongoDB/proxy settings, writes `.env`, builds the images, and starts all services.

</details>

<details>
<summary><b>Bare-metal Linux, macOS, or Windows</b></summary>
<br>

Install **Python 3.10–3.12**, **FFmpeg**, **MongoDB**, and optionally **N_m3u8DL-RE**. Then:

```bash
git clone https://github.com/TgbotWorld/animedekho-bot.git
cd animedekho-bot
python3 -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
python -m pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env              # Edit with your credentials
python main.py
```

For automatic Playwright DGT gate unlocking on headless Linux:

```bash
python -m playwright install --with-deps chromium
xvfb-run -a --server-args='-screen 0 1366x768x24' python main.py
```

</details>

<details>
<summary><b>Railway &amp; PaaS deployment</b></summary>
<br>

[`railway.json`](railway.json) builds from [`Dockerfile`](Dockerfile) with `ON_FAILURE` restarts (max 10 retries). Import the repo into Railway, set your `.env` variables, attach MongoDB if needed, and deploy. A [`Procfile`](Procfile) is also included for worker-style hosts.

</details>

<img src="assets/divider.png" width="100%" alt="">

## Configuration

Copy [`.env.example`](.env.example) to `.env` and fill in the required keys. Environment variables take precedence over legacy `config.py` values.

### Required

| Variable | Description |
|---|---|
| `API_ID` / `API_HASH` | Telegram API credentials from [my.telegram.org](https://my.telegram.org) |
| `BOT_TOKEN` | Main bot token from [@BotFather](https://t.me/BotFather) |
| `OWNER_ID` | Telegram numeric user ID of the bot owner |
| `MAIN_CHANNEL` | Main library channel ID (e.g. `-1001234567890`) |
| `MONGO_URI` | MongoDB Atlas or local connection URI |

### Optional — Core &amp; Branding

| Variable | Default | Description |
|---|---|---|
| `DATABASE_NAME` | `animedekho_bot` | MongoDB database name |
| `ADMINS` | — | Additional space-separated admin user IDs |
| `LOG_CHANNEL` / `DUMP_CHANNEL` | `0` | Log destination and file dump storage channel |
| `ONGOING_CHANNEL` | `0` | Ongoing release notification channel |
| `FSUB_CHANNEL` / `FSUB_MOD` | `MAIN_CHANNEL` / `on` | Force-subscribe channel and expiring-link mode |
| `DEFAULT_SOURCE` | `4KHDHub` | Initial default provider before `/source` overrides it in MongoDB |
| `AUTO_SEARCH` / `AUTO_THUMB` | `on` / `on` | Plain-text anime search and automatic card generation |
| `AUTO_SCHEDULE_POST` | `off` | Post the daily airing schedule automatically at midnight IST |
| `AUTO_DELETE_TIME` | `600` | Auto-delete delay (seconds) for user-delivered files |
| `START_PIC` / `FSUB_PIC` | — | Custom `/start` and ForceSub artwork URLs |
| `DEFAULT_ANIME_THUMB` / `DEFAULT_MOVIE_THUMB` | Unsplash defaults | Fallback artwork URLs |
| `AI_API_KEY` / `AI_BASE_URL` / `AI_MODEL` | — / OpenAI / `gpt-4o` | OpenAI-compatible `/ai` assistant settings (`AI_ENABLED=true`) |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR` |

### Optional — Proxy, Cloudflare Bypass &amp; Gate Browser

| Variable | Default | Description |
|---|---|---|
| `MTPROTO_PROXY` | — | **Telegram MTProto connection only** (HTTP, SOCKS5, or `https://t.me/proxy?...`). All scrapers and media downloads go direct. |
| `CF_BYPASS_URL` | `https://cf-bypass.go.altare.global` | Cloudflare Bypass API base URL (replaces `cloudscraper`) |
| `CF_BYPASS_API_KEY` | — | API key sent as `X-Api-Key` for challenged sites (e.g. `link.animedrive.in`) |
| `DGT_GATE_BROWSER` | `auto` | Playwright Chromium gate unlock (`auto`, `on`, or `off`) |
| `DGT_GATE_WAIT` / `DGT_GATE_TIMEOUT` | `42` / `150` | Gate timer wait (seconds) and hard unlock timeout (seconds) |

```dotenv
# Supported MTPROTO_PROXY formats (Telegram traffic only):
# MTPROTO_PROXY=http://user:pass@host:port
# MTPROTO_PROXY=socks5://user:pass@host:port
# MTPROTO_PROXY=https://t.me/proxy?server=host&port=443&secret=ee...
```

> **Live overrides:** Default source, channels, album mode, worker bots, proxy, and API settings can all be updated interactively from Telegram via `/connect` without rebuilding containers. To pin a specific mirror origin, set `<KEY>_BASE_URL` (e.g. `4KHDHUB_BASE_URL` / `ANIMEDEKHO_BASE_URL` / `DEADTOONS_BASE_URL`) as listed in `.env.example`.

<img src="assets/divider.png" width="100%" alt="">

## Commands

Run `/commands` inside Telegram for the interactive categorized menu, or `/connect` for the unified owner setup hub.

### General

| Command | Action |
|---|---|
| `/start` | Open the main welcome menu |
| `/search` | Search anime and movies |
| `/autosearch` | Toggle automatic search on plain text messages |
| `/browser_source` *(aliases: `/browse`, `/browse_source`)* | Browse recent releases by provider |
| `/schedule` | View airing and upcoming episodes |
| `/commands` | Open the interactive command guide |
| `/help` / `/tutorial` | Usage tips and troubleshooting |

<details>
<summary><b>Owner Hub, Channels &amp; Library Management</b></summary>
<br>

| Command | Purpose |
|---|---|
| `/connect` | Unified interactive hub for channels, bots, userbot, APIs, proxy, and sources |
| `/settings` | Interactive runtime settings and live toggles |
| `/source` *(alias: `/setsource`)* | View or switch the default search/download source |
| `/bypass <url>` | Manually resolve any supported page or shortener URL |
| `/setdump` *(alias: `/dumpchannel`)* | Set the media dump storage channel |
| `/setchannellink` | Set the public channel invite/link |
| `/autochannel` / `/createchannel` / `/channels` | Manage automatic and dedicated series channels |
| `/mapchannel` / `/unmapchannel` | Map or unmap a dedicated channel for a series |
| `/albummode` / `/refreshalbums` | Switch album behavior and re-render existing posts |
| `/setaudio` | Configure default audio preference/mapping |
| `/postsched` | Post the airing schedule on demand |
| `/automonitor` *(alias: `/monitor`)* | Enable/disable automatic new-episode monitoring |
| `/delete` | Remove a series or cached file entry |
| `/linkgate` | Protect album downloads behind a second-channel gate (`request` / `timer` / `link` / `off`) |
| `/endsticker` | Set a celebratory sticker for completed seasons (`clear` to disable) |
| `/cancel` | Cancel an active interactive flow or job |

</details>

<details>
<summary><b>Users, Moderation, Broadcasts &amp; Diagnostics</b></summary>
<br>

| Command | Purpose |
|---|---|
| `/stats` | Runtime, VPS, and database statistics |
| `/health` *(alias: `/status`)* | Service health check (MongoDB, CF-Bypass, VidStream, runtime) |
| `/logs` / `/errors` / `/clearerrors` | Inspect recent logs/errors and clear error history |
| `/users` | View total user analytics |
| `/adduser` / `/removeuser` / `/approvedusers` *(`/whitelist`)* | Manage allowed users |
| `/ban` / `/unban` *(`/uban`)* | Moderate users |
| `/broadcast` / `/pbroadcast` / `/dbroadcast` | Text, photo, and document broadcasts |
| `/fsub` / `/fsub_mod` / `/dlt_time` | ForceSub channel, expiring-link mode, and auto-delete timer |
| `/poststyle` / `/startstyle` / `/epstyle` / `/schedstyle` | Check modern card UI status |
| `/startpic` | Set or clear custom `/start` artwork |

</details>

<details>
<summary><b>Thumbnails, AI Assistant, Worker Bots &amp; Userbot</b></summary>
<br>

| Command | Purpose |
|---|---|
| `/setthumb` / `/viewthumb` / `/delthumb` | Manage custom upload video thumbnails |
| `/thumbuser` / `/thumblogo` | Customize card brand handle and logo |
| `/ai` / `/setai` | Query and configure the OpenAI-compatible admin assistant |
| `/addbot` / `/delbot` / `/bots` | Add, remove, and list child worker bots |
| `/setbotquality` | Assign quality tiers (`480p`, `720p`, `1080p`, `4k`, `all`) to workers |
| `/login` / `/logout` / `/userbot` | Manage the optional Telegram userbot session |

</details>

<img src="assets/divider.png" width="100%" alt="">

## Architecture

```mermaid
flowchart LR
    U[User &amp; release monitor] --> S{Multi-source resolver}
    S --> API[Direct APIs &amp; scrapers<br/>4KHDHub · AnimeDekho · DeadToons · +7]
    API --> UNL[Unpack &amp; bypass layer<br/>greenmotors · HubCloud/TBOX · zipper · JuicyCodes · CF-Bypass]
    UNL --> P[Health probes &amp; quality match]
    P --> DL[N_m3u8DL-RE · aria2c · FFmpeg<br/>+ auto ZIP/MKV extraction]
    DL --> TH[Metadata &amp; Aurora Thumbnail Studio]
    TH --> TG[WZGram MTProto upload]
    TG --> DB[(MongoDB index)]
    TG --> CH[Master channel album]
    W[Worker bot swarm] -. quality routing .-> CH
    V[VidStream sidecar :4030] -. embed decrypt .-> UNL
```

### Repository Layout

```text
animedekho-bot/
├── api/                  # AnimeDekho async client, DGT REST/HTML parser & models
├── bot/
│   ├── handlers/         # Commands, callbacks, /connect hub, /bypass, AI, schedule, workers
│   ├── telegram/         # WZGram / Pyrogram compatibility layer
│   ├── database.py       # Motor MongoDB persistence & indexes
│   ├── downloader.py     # Unified downloader, ZIP extractor, FFprobe & job manager
│   └── source_config.py  # Runtime default source registry & aliases
├── config/               # Centralized Settings dataclasses
├── extractors/           # 10 source extractors, domain resolver, HubCloud/TBOX, JuicyCodes, shorteners
├── utils/                # HTTP client, CF-Bypass session, AniList/TMDB, matching & MTProto proxy
├── vidstream-api/        # Node/TypeScript VidStream decryption sidecar (port 4030)
├── assets/               # Banner, divider, footer, fonts & thumbnail showcases
├── tests/                # Offline unit & regression suites
├── Dockerfile            # Python 3.11 + FFmpeg + N_m3u8DL-RE + Playwright + Xvfb
└── docker-compose.yml    # Bot + VidStream sidecar + optional MongoDB 7 profile
```

<img src="assets/divider.png" width="100%" alt="">

## Troubleshooting

| Symptom | What to check |
|---|---|
| `ModuleNotFoundError: wzgram` | Activate your virtualenv and run `pip install -r requirements.txt` |
| `FFmpeg not found in PATH` | Install FFmpeg or use the Docker image (`ffmpeg -version`) |
| `ServerSelectionTimeoutError` | Verify `MONGO_URI`, Atlas IP allowlist, or start with `--profile mongo` |
| Telegram `FLOOD_WAIT` | Let built-in backoff finish; reduce concurrent bulk requests |
| `403` / Cloudflare challenge on `link.animedrive.in` | Configure `CF_BYPASS_API_KEY` (and `CF_BYPASS_URL` if self-hosted) |
| AnimeDekho `/watch` stays gated | Ensure `DGT_GATE_BROWSER` is not `off`, Chromium is installed, and `xvfb-run` is active |
| 4KHDHub skips a release | Releases > 2000 MB exceed Telegram's bot upload cap; Pixeldrain hotlink captchas fail cleanly so fallback sources take over |
| Proxy not taking effect | Set `MTPROTO_PROXY` (Telegram connection only) and recreate the container with `--force-recreate` |

<img src="assets/divider.png" width="100%" alt="">

## Verification

Run the extractor, resolver, and bypass regression suite offline (with `pytest` and `anyio` installed):

```bash
python3 -m compileall -q api extractors utils config
python3 -m pytest tests/test_sources_and_resolver_upgrade.py tests/test_deadtoons.py tests/test_bypass.py -k "not trio" -v
```

Run the full bot suite (requires `requirements.txt`, including `wzgram`):

```bash
python3 -m pytest tests/ -k "not trio" -q
PYTHONPATH=. python3 tests/test_v3_offline.py
```

VidStream sidecar checks:

```bash
cd vidstream-api/src-code
npm install
npm test
```

<img src="assets/divider.png" width="100%" alt="">

## Standalone AnimeDekho website API client

`api/animedekho_client.py` is a standalone, end-to-end HTTP client for the
live `animedekho.tv` site (reverse-engineered with `reverse-api-engineer`).
It covers search, series metadata and seasons, episode listings, the
DGT watch API (including automatic ad-gate unlock), embed servers, and direct
VidStream/ravok HLS stream resolution.

```python
from api.animedekho_client import AnimeDekhoClient

client = AnimeDekhoClient()

results = client.search_titles("naruto")
series = client.find_first_series("naruto")
series_info = client.get_series(series["url"])
episodes = client.get_episodes(series_info["series_id"], season=1)

episode = client.get_episode(episodes[0]["url"])
watch = client.get_watch_sources(
    episode["series_id"], episode["episode_id"], referer=episode["url"]
)
servers = client.visible_servers(watch)
stream = client.resolve_stream(servers[0]["embed"])
print(stream["stream_url"])
```

Run the full live demo (search → series → seasons → episode → servers → HLS):

```bash
python3 api/animedekho_client.py
```

The client works without captured cookies: it fetches a fresh WordPress REST
nonce from `/browse/` and unlocks the signed `dgt_verify` gate automatically.
Optional `ANIMEDEKHO_BASE_URL`, `ANIMEDEKHO_USER_AGENT`, `ANIMEDEKHO_COOKIE`,
and `ANIMEDEKHO_WP_NONCE` settings are read from the project `.env`
(see `.env.example`). Captured HAR and the raw RAE output are kept under
`~/.reverse-api/runs/ae46d32f42af/` and `scripts/` respectively.

---

## Standalone website API clients for every source

Each source has a self-contained client under `api/<source>_client.py`
(`requests` + `BeautifulSoup`, no Telegram runtime). All read optional
`<SOURCE>_BASE_URL` overrides from the project `.env` and share helpers in
`api/_web_common.py` (title/season ranking, WordPress listing parser,
quality/size detection, HubCloud/Pixeldrain resolvers, optional CF-Bypass).

| Source | Module | Live-verified flow | Notes |
| --- | --- | --- | --- |
| 4KHDHub (anime only) | `api/fourkhdhub_client.py` | HTML search filtered to anime → series page file list → mediator decode → HubCloud → Pixeldrain API metadata | Pixeldrain may hotlink-captcha from some IPs (`playable: false`, metadata still returned) |
| AnimeDekho | `api/animedekho_client.py` | WordPress REST nonce → DGT ad-gate auto-unlock → VidStream/ravok HLS | Full search/catalog/stream resolution |
| AnimeDubHindi | `api/animedubhindi_client.py` | WP REST search → pro-episode directory → HubCloud → Pixeldrain 206 | Exposes older seasons via WP REST |
| RareAnimes | `api/rareanimes_client.py` | WP search → season post episodes → zipper `#goBtn` two-step gate → HubCloud → Pixeldrain 206 | Works through `animetoonhindi.com` zipper pages |
| DeadToons | `api/deadtoons_client.py` | HTML search → post slug → public episode API → own-shortener gate (wait) → callback → HubCloud → Pixeldrain 206 | 720p requests prefer `720p x265 10bit` |
| ToonWorld4All | `api/toonworld4all_client.py` | WP search → archive `window.__PROPS__` encodes → redirect props | Final mirrors currently gated by ShrinkMe/Turnstile; returns `gated: true`, `gate_url`, parsed mirror metadata |
| TOONo | `api/toono_client.py` | WP search → series episode list → `?trembed=1` embed → inner player iframe | Returns player embed URL + `alternates` (player internally encrypts its stream) |
| AnimeDrive | `api/animedrive_client.py` | WP search → post `link.animedrive.in` → `.adc-ep` cards → reversed-base64 `/dl/` decode → HubCloud | `link.animedrive.in` Cloudflare-gated here; returns `gated: true` unless `CF_BYPASS_URL`/`CF_BYPASS_API_KEY` is configured |
| ToonFlix | `api/toonflix_client.py` | WP search → season post drive base64 `ep=N` → quality cards → `go.php` token/start redirect | RynGuard/Turnstile gate here; returns `gated: true` unless external CF-Bypass is configured |
| ToonAnime | `api/toonanime_client.py` | Mirror probe + generic parser if revived | All known mirrors currently parked/expired/challenged; `check_availability()` reports per-mirror status |

Example:

```python
from api import (
    FourKHDHubClient, RareAnimesClient, AnimeDubHindiClient,
    DeadToonsClient, ToonWorld4AllClient, ToonoClient,
    AnimeDriveClient, ToonFlixClient, ToonAnimeClient,
)

deadtoons = DeadToonsClient()
result = deadtoons.resolve_episode("Naruto Shippuden", season=1, episode=1, quality_pref="720p")
print(result["url"], result["quality"], result["server"])

toono = ToonoClient()
print(toono.resolve_episode("Naruto Shippuden", 1, 1)["url"])

print(ToonAnimeClient().check_availability())  # per-mirror live/dead report
```

Each module also runs a live demo (`python3 api/<source>_client.py`) that
prints search results, parsed metadata, and resolution output.

Optional external CF-Bypass service (disabled by default via empty values):

```dotenv
CF_BYPASS_URL=
CF_BYPASS_API_KEY=
```

When configured, gated clients call `/solve/clearance/pass` and retry once.
When left empty, no local captcha service is started and gated sources report
`gated: true` with the gate URL instead of failing silently.

---

## License

Released under the **MIT License**. See [`LICENSE`](LICENSE) for details.

<div align="center">
  <br>
  <b>Built for the anime community.</b>
  <br>
  If AnimeDekho Bot helps power your channel, consider giving it a ⭐ on <a href="https://github.com/TgbotWorld/animedekho-bot">GitHub</a>!
  <br><br>
  <img src="assets/footer.png" width="100%" alt="">
</div>
