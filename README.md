# TGVideoBot

Telegram bot (Python + aiogram 3): send a Douyin / YouTube / … link (including messy share text) and the bot downloads the video and uploads it back to the chat.

## Architecture (plan 2, with a seam for plan 3)

```
message → extract_urls → download queue (bounded) → N download workers
        → upload queue → M upload workers (FSInputFile) → cleanup job dir
```

- `downloaders/`: `Downloader` Protocol + `DownloaderRegistry` (ordered candidates, auto fallback on failure).
  - `DouyinApiDownloader` (only when `DOUYIN_BACKEND=api` and `DOUYIN_API_URL` set) → `DouyinLocalDownloader` → generic `YtDlpDownloader`.
- `pipeline.py`: dual queue, concurrency limits, `get_stats()`, graceful `start()/stop()`.
- `bot.py` / `main.py`: `/start`, `/status`, link auto-queueing, user whitelist.

## Quick start

```bash
cp .env.example .env   # set BOT_TOKEN
pip install -e ".[dev]"
python -m tgvideobot.main
# or: docker compose up -d --build
```
`ffmpeg` is required by yt-dlp to merge streams (included in the Dockerfile).

## Configuration

| Variable | Default | Description |
|---|---|---|
| `BOT_TOKEN` | – | Telegram bot token |
| `BOT_API_BASE_URL` | – | Local Bot API Server URL, e.g. `http://telegram-bot-api:8081` |
| `BOT_API_LOCAL_MODE` | `false` | Enable `--local` file-path mode of the Local Bot API Server |
| `ALLOWED_USER_IDS` | empty (everyone) | Comma-separated or JSON list of user ids |
| `DOWNLOAD_DIR` | `./data/downloads` | Per-job subdirectories are created here |
| `DOWNLOAD_CONCURRENCY` | `2` | Download workers |
| `UPLOAD_CONCURRENCY` | `2` | Upload workers |
| `MAX_QUEUE_SIZE` | `100` | Download queue bound; extra links are rejected |
| `CLEANUP_AFTER_UPLOAD` | `true` | Delete job dir after upload (also on failure) |
| `YTDLP_COOKIES_FILE` | – | Netscape cookies file for yt-dlp |
| `DOUYIN_BACKEND` | `local` | `local` or `api` |
| `DOUYIN_API_URL` | – | Douyin parsing sidecar base URL |

## Large files: Local Bot API Server

Official API limits uploads to 50MB. Run `telegram-bot-api` (see commented block in `docker-compose.yml`), set `BOT_API_BASE_URL` and `BOT_API_LOCAL_MODE=true`, and mount a shared volume at the same path in both containers (put `DOWNLOAD_DIR` inside it).

## Upgrading from plan 2 to plan 3 (Douyin sidecar)

1. Run a standalone Douyin parsing API container (see commented `douyin-api` in `docker-compose.yml`), sharing a volume if desired.
2. Set `DOUYIN_BACKEND=api` and `DOUYIN_API_URL=http://douyin-api:8000`.
3. The sidecar must expose `GET /parse?url=<share url>` returning JSON `{"video_url", "title", "cover", "duration", "width", "height", "id"}`. The bot streams `video_url` into the job dir. If the sidecar fails, the registry falls back to local Douyin → yt-dlp automatically.

No other code changes are needed; new sites = implement `Downloader` and register it in `downloaders/__init__.py:build_registry`.

## Notes

- `DouyinLocalDownloader` currently delegates to yt-dlp; Douyin often needs fresh cookies (`YTDLP_COOKIES_FILE`). Override `_fetch` to plug in a native parser.

## Tests

```bash
pytest
```
