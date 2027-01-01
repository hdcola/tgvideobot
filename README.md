**English** | [简体中文](README.zh-CN.md)

# TGVideoBot

A Telegram bot (Python + aiogram 3). Drop a link — even buried in messy share text — and the bot downloads the video, or renders the post/article as a native Telegram rich message, right in the chat.

> 📘 Deployment and full configuration guide: [docs/DEPLOY.md](docs/DEPLOY.md) (Chinese)

## Features

### Supported platforms (no cookies required by default)

| Platform | How it works |
|---|---|
| **YouTube** | `yt-dlp` + `yt-dlp-ejs` with a JS runtime (`deno` / `node`) |
| **Douyin** | Option 2: mobile share-page SSR parsing (default). Option 3 (optional): v5 sidecar API |
| **X / Twitter** | `yt-dlp` with `fxtwitter` fallback. Videos; multi-image posts as a single-bubble `RichMessage` Collage (more than 10 photos supported); X Article long-form posts with ordered text and images, native tables, LaTeX math and dividers |
| **Xiaohongshu / RedNote** | Mobile User-Agent + SSR parsing |
| **Facebook** | `yt-dlp` |
| **Instagram** | `yt-dlp` |
| **Threads** | `threads.com` / `threads.net`: OpenGraph + public `/embed` page (full text, images, video) |
| **Apple Music** | `music.apple.com` single tracks (`?i=` or `/song/`): official iTunes metadata/cover + full audio matched from public YouTube search via `yt-dlp` (no DRM bypass; falls back to the official 30s preview, or set `APPLE_MUSIC_YOUTUBE_FALLBACK=false` for preview only), sent as a single-bubble audio `RichMessage` (cover card if no preview) |
| **Apple Podcasts** | `podcasts.apple.com` single episodes (`?i=`): iTunes Lookup API, sent as a single-bubble audio `RichMessage` with collapsible show notes (`yt-dlp` fallback) |
| **WeChat Official Account articles** | `mp.weixin.qq.com`, ordered text and images |

Extra domains can be added with `EXTRA_SUPPORTED_DOMAINS`.

### Telegram `sendRichMessage`

- Text and images in a single bubble.
- `InputRichBlockDetails` smart collapsing for long content.
- 30,000-character limit per message; longer articles are automatically split on block boundaries into up to 3 messages.
- Safe fallback to regular messages if a rich message cannot be sent.

### Large files: Local Bot API Server

Breaks the 50 MB limit of the official API, up to 2 GB. File size is pre-checked before downloading and verified again before uploading.

### Dual-queue concurrency control

Separate download and upload queues with bounded workers: `DOWNLOAD_CONCURRENCY`, `UPLOAD_CONCURRENCY` and `MAX_QUEUE_SIZE`. When the queue is full, extra links are rejected politely.

### Group chat support

- Domain pre-filtering: only supported links are processed, everything else is ignored silently.
- Reads links from both message text and `caption`.
- Ignores messages from other bots.
- Forum Topics: replies stay in the originating `message_thread_id`.

### Access control and commands

| Command | Description |
|---|---|
| `/start` | Greeting |
| `/status` | Current download / upload queue status |
| `/id` | Always available: shows chat id, your user id and topic `message_thread_id` |
| `/allow` | Admins only: authorize the current group, or remotely `/allow -1001234567890` |
| `/disallow` | Admins only: revoke a group |
| `/allowuser` | Admins only: authorize a user by `/allowuser <user_id>`, by replying to their message, or by replying to a forwarded message |
| `/disallowuser` | Admins only: revoke a dynamically authorized user |
| `/allowlist` | Admins only: show static (`.env`) and dynamic whitelists plus admins |
| `/help` | Common commands; admins also see the admin commands |

- Config: `ADMIN_USER_IDS`, `ALLOWED_USER_IDS`, `ALLOWED_CHAT_IDS`. Groups authorized with `/allow` are persisted to `data/allowed_chats.json`. Groups listed in `ALLOWED_CHAT_IDS` can only be removed by editing `.env`.
- If `ADMIN_USER_IDS` is empty it falls back to `ALLOWED_USER_IDS`; both empty disables the commands.
- If all whitelists (users, static chats, dynamic chats) are empty, everyone is allowed; otherwise the user id OR chat id must match.

### Interaction flow

1. The bot replies to your message with a status message.
2. The status message is edited in place to show progress (queued → downloading → uploading).
3. On completion the bot replies to your message with the content and deletes the status message.

## Architecture

```
message → extract_urls → download queue (bounded) → N download workers
        → upload queue → M upload workers → cleanup job dir
```

`downloaders/` defines a `Downloader` protocol and a `DownloaderRegistry` with ordered candidates and automatic fallback (e.g. Douyin sidecar → local share-page parser → `yt-dlp`). To add a site, implement `Downloader` and register it in `downloaders/__init__.py:build_registry`.

## Quick start

### Virtualenv

```bash
cp .env.example .env   # set BOT_TOKEN
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python -m tgvideobot.main
```

`ffmpeg` is required to merge streams. YouTube additionally needs a JS runtime (`deno` or `node`).

### Docker (one-click Compose, GHCR image)

```bash
cp .env.example .env   # set BOT_TOKEN
docker compose up -d   # pulls ghcr.io/hdcola/tgvideobot:latest (amd64 + arm64)
```

With the Local Bot API Server (uploads up to 2GB; set `BOT_API_BASE_URL=http://telegram-bot-api:8081`, `BOT_API_LOCAL_MODE=true`, `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` in `.env`):

```bash
docker compose --profile local-api up -d
```

The image ships with `ffmpeg`, `ffprobe`, `nodejs` and `yt-dlp-ejs`, so it works out of the box. `./data` is mounted at `/app/data` (allowlists + downloads); both containers share `/app/data/downloads` at the same path.

## Configuration overview

| Variable | Default | Description |
|---|---|---|
| `BOT_TOKEN` | – | Telegram bot token |
| `BOT_API_BASE_URL` | – | Local Bot API Server URL, e.g. `http://telegram-bot-api:8081` |
| `BOT_API_LOCAL_MODE` | `false` | Enable `--local` file-path mode |
| `MAX_UPLOAD_SIZE_MB` | auto (50 / 2000 local) | Skip videos larger than this |
| `ALLOWED_USER_IDS` | empty (everyone) | Comma-separated or JSON list of user ids |
| `ALLOWED_CHAT_IDS` | empty | Chat/group ids (may be negative) |
| `ADMIN_USER_IDS` | empty | Users allowed to run `/allow` / `/disallow` |
| `ALLOWED_CHATS_FILE` | `data/allowed_chats.json` | Groups authorized at runtime |
| `ALLOWED_USERS_FILE` | `data/allowed_users.json` | Users authorized at runtime via `/allowuser` (never become admins) |
| `EXTRA_SUPPORTED_DOMAINS` | empty | Extra domains to auto-download |
| `DOWNLOAD_DIR` | `./data/downloads` | Per-job subdirectories are created here |
| `DOWNLOAD_CONCURRENCY` | `2` | Download workers |
| `UPLOAD_CONCURRENCY` | `2` | Upload workers |
| `MAX_QUEUE_SIZE` | `100` | Download queue bound |
| `CLEANUP_AFTER_UPLOAD` | `true` | Delete job dir after upload |
| `YTDLP_COOKIES_FILE` | – | Optional Netscape cookies file for yt-dlp |
| `YTDLP_JS_RUNTIMES` | auto | JS runtime for yt-dlp (`deno` / `node`) |
| `YTDLP_RETRIES` / `YTDLP_FRAGMENT_RETRIES` | `3` / `5` | yt-dlp retries |
| `DOUYIN_BACKEND` | `local` | `local`: share-page parser → yt-dlp. `api`: v5 sidecar → local → yt-dlp |
| `DOUYIN_API_URL` / `DOUYIN_API_KEY` | – | v5 sidecar base URL and API key (scope `douyin:read`) |

See [docs/DEPLOY.md](docs/DEPLOY.md) for the full guide, including the Douyin v5 sidecar setup.

## Tests

```bash
pytest
```

## License

This project is licensed under the [MIT + No Capture License (MITNC-1.1)](LICENSE) (`LicenseRef-MITNC-1.1`).
