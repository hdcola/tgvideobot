# TGVideoBot

Telegram bot (Python + aiogram 3): send a Douyin / YouTube / X / Xiaohongshu / Facebook / Instagram / WeChat article (mp.weixin.qq.com) / … link (including messy share text) and the bot downloads the video and uploads it back to the chat.

> 📘 **部署与完整配置说明（中文）：[docs/DEPLOY.md](docs/DEPLOY.md)**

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

## Group authorization commands

- `/id` – always available; replies with the chat id, your user id (and topic `message_thread_id`).
- `/allow` / `/disallow` – admins only (`ADMIN_USER_IDS`, falling back to `ALLOWED_USER_IDS`). Run inside a group to authorize/revoke it, or remotely in a private chat: `/allow -1001234567890`. Groups listed in `.env` `ALLOWED_CHAT_IDS` can only be removed by editing `.env` and restarting.
- Access: when `ALLOWED_USER_IDS`, `ALLOWED_CHAT_IDS` and the dynamic list are all empty everyone is allowed; otherwise user id OR chat id (static or dynamic) must match.

## Configuration

| Variable | Default | Description |
|---|---|---|
| `BOT_TOKEN` | – | Telegram bot token |
| `BOT_API_BASE_URL` | – | Local Bot API Server URL, e.g. `http://telegram-bot-api:8081` |
| `BOT_API_LOCAL_MODE` | `false` | Enable `--local` file-path mode of the Local Bot API Server |
| `ALLOWED_USER_IDS` | empty (everyone) | Comma-separated or JSON list of user ids |
| `ALLOWED_CHAT_IDS` | empty | Chat/group ids (may be negative); allowed if user OR chat matches |
| `ADMIN_USER_IDS` | empty | Users allowed to run `/allow` / `/disallow`; falls back to `ALLOWED_USER_IDS`, both empty = commands disabled |
| `ALLOWED_CHATS_FILE` | `data/allowed_chats.json` | JSON file of groups authorized at runtime via `/allow` (merged with `ALLOWED_CHAT_IDS`) |
| `EXTRA_SUPPORTED_DOMAINS` | empty | Extra domains to auto-download besides built-ins |
| `DOWNLOAD_DIR` | `./data/downloads` | Per-job subdirectories are created here |
| `DOWNLOAD_CONCURRENCY` | `2` | Download workers |
| `UPLOAD_CONCURRENCY` | `2` | Upload workers |
| `MAX_QUEUE_SIZE` | `100` | Download queue bound; extra links are rejected |
| `CLEANUP_AFTER_UPLOAD` | `true` | Delete job dir after upload (also on failure) |
| `MAX_UPLOAD_SIZE_MB` | auto (50 / 2000 local) | Skip videos larger than this |
| `YTDLP_COOKIES_FILE` | – | Netscape cookies file for yt-dlp |
| `YTDLP_JS_RUNTIMES` | auto | JS runtime for yt-dlp (`deno`/`node`) |
| `YTDLP_RETRIES` / `YTDLP_FRAGMENT_RETRIES` | `3` / `5` | yt-dlp retries |
| `DOUYIN_BACKEND` | `local` | `local`: Douyin local (mobile share page parser) → yt-dlp. `api`: v5 sidecar → local → yt-dlp |
| `DOUYIN_API_URL` | – | Douyin parsing sidecar base URL |
| `DOUYIN_API_KEY` | – | Sidecar API key (`X-API-Key`, scope `douyin:read`) |

## Large files: Local Bot API Server

Official API limits uploads to 50MB. Run `telegram-bot-api` (see commented block in `docker-compose.yml`), set `BOT_API_BASE_URL` and `BOT_API_LOCAL_MODE=true`, and mount a shared volume at the same path in both containers (put `DOWNLOAD_DIR` inside it).

## Upgrading from plan 2 to plan 3 (Douyin sidecar)

1. Run the [Douyin_TikTok_Download_API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API) v5 stack (api, worker, postgres, redis, plus `--profile browser`; see the comment in `docker-compose.yml`). With the browser profile it mints guest identities itself, so **no manual Douyin cookie is needed**. (The old v4 image `V4.1.2` is not usable out of the box: its baked-in cookie is expired and Douyin returns 403 until you supply your own.)
2. Create an admin on first start, then an API key with scope `douyin:read`. Set `DOUYIN_BACKEND=api`, `DOUYIN_API_URL=http://127.0.0.1:8000`, `DOUYIN_API_KEY=dtk_...`.
3. Contract used by `DouyinApiDownloader`: `POST /api/v1/parse?wait=25` with `X-API-Key` and body `{"url": ...}` returns an envelope `{"success", "data", "error"}`; a `202 {"task_id"}` is polled via `GET /api/v1/tasks/{id}` (content at `data.data`). From `data.media.video` it takes the watermark-free `url` plus mirror `urls` (tried in order), `size_bytes`, and `data.media.access.referer`; the CDN request is sent with that `Referer` and a browser `User-Agent`. `max_file_bytes` is enforced from `size_bytes`, `Content-Length` and while streaming (`FileTooLargeError`). If the sidecar fails, the registry falls back to local Douyin → yt-dlp automatically.

No other code changes are needed; new sites = implement `Downloader` and register it in `downloaders/__init__.py:build_registry`.

## Notes

- `DouyinLocalDownloader` parses the `iesdouyin.com` share page (`window._ROUTER_DATA`) with plain `httpx` (no cookies needed), downloads the watermark-free `play` URL, and falls back to yt-dlp on failure.
- `FileTooLargeError` is never retried on another downloader.

## Tests

```bash
pytest
```
