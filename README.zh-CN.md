[English](README.md) | **简体中文**

# TGVideoBot

基于 Python + aiogram 3 的 Telegram 机器人。直接发送链接（哪怕混在杂乱的分享文案里），机器人就会下载视频，或把帖子/文章渲染成原生 Telegram 富消息发回聊天。

> 📘 部署与完整配置说明：[docs/DEPLOY.md](docs/DEPLOY.md)

## 特性

### 支持平台（默认无需 cookies）

| 平台 | 实现方式 |
|---|---|
| **YouTube** | `yt-dlp` + `yt-dlp-ejs`，需 JS runtime（`deno` / `node`） |
| **抖音 Douyin** | 方案 2：移动端分享页 SSR 解析（默认）；方案 3（可选）：v5 sidecar API |
| **X / Twitter** | `yt-dlp`，失败回退 `fxtwitter`。支持视频；多图以单气泡 `RichMessage` Collage 发送（支持超过 10 张）；X Article 长文图文混排、原生表格、LaTeX 数学公式、分隔线 |
| **小红书 Xiaohongshu / RedNote** | 移动端 UA + SSR 解析 |
| **Facebook** | `yt-dlp` |
| **Instagram** | `yt-dlp` |
| **Threads** | `threads.com` / `threads.net`：OpenGraph + 公开 `/embed` 页（完整正文、图片、视频） |
| **Apple Music** | `music.apple.com` 单曲链接（含 `?i=` 或 `/song/`）：官方元数据/封面 + 通过 `yt-dlp` 在 YouTube 公开搜索匹配的完整音频（不绕过 DRM；失败回退官方 30 秒试听，`APPLE_MUSIC_YOUTUBE_FALLBACK=false` 则只发试听），单气泡音频 `RichMessage`（无试听则发封面卡片） |
| **Apple Podcasts** | `podcasts.apple.com` 单集链接（含 `?i=`）：iTunes Lookup API，单气泡音频 `RichMessage` + 智能折叠简介（失败回退 `yt-dlp`） |
| **微信公众号文章** | `mp.weixin.qq.com`，按顺序图文混排 |

可通过 `EXTRA_SUPPORTED_DOMAINS` 增加额外域名。

### Telegram `sendRichMessage`

- 文字与图片同处一个气泡。
- `InputRichBlockDetails` 智能折叠长内容。
- 单条 30,000 字上限；超长文章按块边界自动拆分，最多 3 条。
- 发送失败时安全回退为普通消息。

### 大文件：Local Bot API Server

突破官方 API 的 50MB 限制，最高支持 2GB。下载前预检文件大小，上传前再次校验。

### 双队列并发控制

下载与上传使用独立队列和有限数量的 worker：`DOWNLOAD_CONCURRENCY`、`UPLOAD_CONCURRENCY`、`MAX_QUEUE_SIZE`。队列已满时，多余链接会被友好拒绝。

### 群聊适配

- 域名预过滤：只处理受支持的链接，其他消息静默忽略。
- 同时读取消息正文与 `caption`。
- 忽略其他 Bot 的消息。
- 支持 Forum Topic：回复保持在原 `message_thread_id` 内。

### 权限与命令

| 命令 | 说明 |
|---|---|
| `/start` | 欢迎信息 |
| `/status` | 查看当前下载 / 上传队列状态 |
| `/id` | 始终可用：显示 chat id、你的 user id 以及话题 `message_thread_id` |
| `/allow` | 仅管理员：授权当前群，或远程 `/allow -1001234567890` |
| `/disallow` | 仅管理员：撤销群授权 |
| `/allowuser` | 仅管理员：`/allowuser <user_id>`，或 Reply 对方消息 / Reply 转发消息自动识别并授权用户 |
| `/disallowuser` | 仅管理员：取消动态授权的用户 |
| `/allowlist` | 仅管理员：查看静态（`.env`）与动态白名单及管理员 |
| `/help` | 常用命令；管理员额外显示管理员命令 |

- 配置项：`ADMIN_USER_IDS`、`ALLOWED_USER_IDS`、`ALLOWED_CHAT_IDS`。通过 `/allow` 授权的群会持久化到 `data/allowed_chats.json`；写在 `ALLOWED_CHAT_IDS` 里的群只能改 `.env` 并重启后移除。
- `ADMIN_USER_IDS` 为空时回退到 `ALLOWED_USER_IDS`；两者都为空则命令禁用。
- 用户、静态群、动态群白名单全部为空时允许所有人；否则 user id 或 chat id 任一匹配即可。

### 交互体验

1. 机器人先 Reply 你的消息，发出一条状态消息。
2. 状态消息原地编辑，展示进度（排队 → 下载 → 上传）。
3. 完成后 Reply 你的消息发送内容，并删除状态消息。

## 架构

```
message → extract_urls → download queue (bounded) → N download workers
        → upload queue → M upload workers → cleanup job dir
```

`downloaders/` 定义了 `Downloader` 协议与 `DownloaderRegistry`，按顺序尝试候选并自动回退（如抖音 sidecar → 本地分享页解析 → `yt-dlp`）。新增站点只需实现 `Downloader`，并在 `downloaders/__init__.py:build_registry` 中注册。

## 快速开始

### 虚拟环境

```bash
cp .env.example .env   # 填写 BOT_TOKEN
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python -m tgvideobot.main
```

合并音视频流需要 `ffmpeg`；YouTube 还需要 JS runtime（`deno` 或 `node`）。

### Docker（一键 Compose 部署，GHCR 镜像）

```bash
cp .env.example .env   # 填 BOT_TOKEN
docker compose up -d   # 直接拉取 ghcr.io/hdcola/tgvideobot:latest（amd64 + arm64）
```

使用 Local Bot API Server（上传上限 2GB；在 `.env` 设置 `BOT_API_BASE_URL=http://telegram-bot-api:8081`、`BOT_API_LOCAL_MODE=true`、`TELEGRAM_API_ID`、`TELEGRAM_API_HASH`）：

```bash
docker compose --profile local-api up -d
```

镜像自带 `ffmpeg`、`ffprobe`、`nodejs` 与 `yt-dlp-ejs`，开箱即用。`./data` 挂载到 `/app/data`（白名单 + 下载目录）；两个容器以同一路径共享 `/app/data/downloads`。

## 配置概览

| 变量 | 默认值 | 说明 |
|---|---|---|
| `BOT_TOKEN` | – | Telegram 机器人 token |
| `BOT_API_BASE_URL` | – | Local Bot API Server 地址，如 `http://telegram-bot-api:8081` |
| `BOT_API_LOCAL_MODE` | `false` | 启用 `--local` 文件路径模式 |
| `MAX_UPLOAD_SIZE_MB` | 自动（50 / 本地模式 2000） | 超过该大小的视频会被跳过 |
| `ALLOWED_USER_IDS` | 空（所有人） | 用户 id，逗号分隔或 JSON 列表 |
| `ALLOWED_CHAT_IDS` | 空 | 群/聊天 id（可为负数） |
| `ADMIN_USER_IDS` | 空 | 可执行 `/allow` / `/disallow` 的用户 |
| `ALLOWED_CHATS_FILE` | `data/allowed_chats.json` | 运行时授权的群列表 |
| `ALLOWED_USERS_FILE` | `data/allowed_users.json` | 通过 `/allowuser` 运行时授权的用户（不会成为管理员） |
| `EXTRA_SUPPORTED_DOMAINS` | 空 | 额外自动下载的域名 |
| `DOWNLOAD_DIR` | `./data/downloads` | 每个任务在此创建子目录 |
| `DOWNLOAD_CONCURRENCY` | `2` | 下载 worker 数 |
| `UPLOAD_CONCURRENCY` | `2` | 上传 worker 数 |
| `MAX_QUEUE_SIZE` | `100` | 下载队列上限 |
| `CLEANUP_AFTER_UPLOAD` | `true` | 上传后删除任务目录 |
| `YTDLP_COOKIES_FILE` | – | 可选，yt-dlp 的 Netscape cookies 文件 |
| `YTDLP_JS_RUNTIMES` | 自动 | yt-dlp 的 JS runtime（`deno` / `node`） |
| `YTDLP_RETRIES` / `YTDLP_FRAGMENT_RETRIES` | `3` / `5` | yt-dlp 重试次数 |
| `DOUYIN_BACKEND` | `local` | `local`：分享页解析 → yt-dlp；`api`：v5 sidecar → local → yt-dlp |
| `DOUYIN_API_URL` / `DOUYIN_API_KEY` | – | v5 sidecar 地址与 API key（scope `douyin:read`） |

完整说明（含抖音 v5 sidecar 部署）见 [docs/DEPLOY.md](docs/DEPLOY.md)。

## 测试

```bash
pytest
```

## 许可证

本项目采用 [MIT + No Capture License (MITNC-1.1)](LICENSE)（`LicenseRef-MITNC-1.1`）。
