# TGVideoBot 部署与配置说明

本文档说明所有 `.env` 配置项、三种常见部署方式，以及快速检查与排障。

## 1. 配置项总表

所有配置通过 `.env`（或同名环境变量）读取，`.env` 已被 `.gitignore` 忽略，**不要提交**。

### Telegram 基础与 Local Bot API Server

| 变量 | 类型 | 默认值 | 必填 | 说明 |
|---|---|---|---|---|
| `BOT_TOKEN` | string | – | **是** | BotFather 给出的 token |
| `BOT_API_BASE_URL` | URL | 空（官方 API） | 否 | Local Bot API Server 地址，如 `http://telegram-bot-api:8081` |
| `BOT_API_LOCAL_MODE` | bool | `false` | 否 | 使用 Local Bot API 的 `--local` 文件路径模式（上传不再走 HTTP 流，走共享卷路径） |
| `ALLOWED_USER_IDS` | 逗号分隔或 JSON 列表 | 空 | 否 | 用户白名单；留空 = 所有人可用 |
| `ADMIN_USER_IDS` | 逗号分隔或 JSON 列表 | 空 | 否 | 可使用 `/allow`、`/disallow` 的管理员；留空则回退为 `ALLOWED_USER_IDS`，两者都空则这两个命令被禁用 |
| `ALLOWED_USERS_FILE` | 路径 | `data/allowed_users.json` | 否 | 通过 `/allowuser` 动态授权的用户 ID（JSON），与 `ALLOWED_USER_IDS` 合并生效，不会获得管理员权限；容器部署请放在持久化卷内 |
| `ALLOWED_CHATS_FILE` | 路径 | `data/allowed_chats.json` | 否 | 通过 `/allow` 动态授权的群 ID（JSON），与 `ALLOWED_CHAT_IDS` 合并生效；容器部署请放在持久化卷内 |
| `ALLOWED_CHAT_IDS` | 逗号分隔或 JSON 列表 | 空 | 否 | 群/会话白名单，支持负数群 ID（如 `-1001234567890`）。与 `ALLOWED_USER_IDS` 均为空 = 全部放行；任一非空 = 用户 **或** 群命中即放行，否则静默忽略 |
| `EXTRA_SUPPORTED_DOMAINS` | 逗号分隔或 JSON 列表 | 空 | 否 | 在内置平台域名（YouTube / 抖音 / X(Twitter) / 小红书 / Facebook / Instagram / Threads / Apple Podcasts / Apple Music（官方元数据 + YouTube 公开音频匹配，回退 30 秒试听） / 微信公众号文章）之外额外自动下载的域名，按后缀边界匹配子域名 |

### 并发与队列

| 变量 | 类型 | 默认值 | 必填 | 说明 |
|---|---|---|---|---|
| `DOWNLOAD_DIR` | path | `./data/downloads` | 否 | 下载临时目录，每个任务一个子目录 |
| `DOWNLOAD_CONCURRENCY` | int | `2` | 否 | 下载 worker 数 |
| `UPLOAD_CONCURRENCY` | int | `2` | 否 | 上传 worker 数 |
| `MAX_QUEUE_SIZE` | int | `100` | 否 | 下载队列上限，超出的链接会被拒绝 |
| `CLEANUP_AFTER_UPLOAD` | bool | `true` | 否 | 上传后（含失败）删除任务目录 |

### 大小上限

| 变量 | 类型 | 默认值 | 必填 | 说明 |
|---|---|---|---|---|
| `MAX_UPLOAD_SIZE_MB` | float | 空 → 官方 API 为 `50`，`BOT_API_LOCAL_MODE=true` 时为 `2000` | 否 | 超过上限的视频会在下载前（按预估大小）或下载中/后被跳过，并给出友好提示。`FileTooLargeError` **不会**触发回退到其它下载器，直接提示用户 |

### yt-dlp

| 变量 | 类型 | 默认值 | 必填 | 说明 |
|---|---|---|---|---|
| `YTDLP_COOKIES_FILE` | path | 空 | 否 | Netscape 格式 cookies 文件（YouTube 受限视频等） |
| `YTDLP_JS_RUNTIMES` | string | 空（自动探测 PATH 中的 deno/node） | 否 | yt-dlp 解 YouTube JS 挑战用，格式 `deno` / `node` / `node:/path/to/node`，逗号分隔 |
| `YTDLP_RETRIES` | int | `3` | 否 | 整个请求的重试次数（应对临时 403） |
| `YTDLP_FRAGMENT_RETRIES` | int | `5` | 否 | 单个分片的重试次数 |
| `APPLE_MUSIC_YOUTUBE_FALLBACK` | bool | `true` | 否 | Apple Music 单曲优先用 yt-dlp 在 YouTube 公开搜索同曲目音频（按时长/标题打分选曲，沿用 `YTDLP_*` 配置，不绕过 DRM）；失败自动回退官方 30 秒试听，设为 `false` 则只发试听 |

### 抖音后端切换

| 变量 | 类型 | 默认值 | 必填 | 说明 |
|---|---|---|---|---|
| `DOUYIN_BACKEND` | `local` \| `api` | `local` | 否 | 抖音解析后端，见下表 |
| `DOUYIN_API_URL` | URL | 空 | `api` 时必填 | v5 sidecar 基础地址，如 `http://127.0.0.1:8000` |
| `DOUYIN_API_KEY` | string | 空 | `api` 时必填（sidecar 开启鉴权时） | 在**你自己部署的 v5 实例**中生成的本地鉴权密钥（scope `douyin:read`），通过 `X-API-Key` 发送；属于机密，仅放 `.env` |

`DOUYIN_BACKEND` 行为（`downloaders/__init__.py:build_registry`，按顺序尝试，失败自动回退）：

| 取值 | 抖音链接的尝试顺序 | 说明 |
|---|---|---|
| `local`（默认） | `DouyinLocalDownloader` → `yt-dlp` | 方案 2：纯 httpx 解析 `iesdouyin.com` 移动端分享页 `window._ROUTER_DATA`，`playwm → play` 取无水印地址，无需 cookies、无需额外服务；解析失败回退 yt-dlp |
| `api` | `DouyinApiDownloader`（v5 sidecar）→ `DouyinLocalDownloader` → `yt-dlp` | 方案 3：调用 v5 `POST /api/v1/parse?wait=25`（`202` 轮询、镜像 urls、`access.referer`、`size_bytes` 预检）；sidecar 不可用时先降级到方案 2，再到 yt-dlp。`DOUYIN_API_URL` 为空时等同于 `local` |

两种后端下 `FileTooLargeError` 都直接透传，不会触发回退。非抖音链接始终走 `yt-dlp`。

### 群聊使用

Bot 只对**受支持平台域名**的链接自动入队，其它消息（含不支持的链接）一律静默忽略；会读取消息正文 `text` 与媒体说明 `caption`，并忽略所有 Bot（含自己）发的消息。话题群（Forum Topic）的回复会自动发到原话题（`message_thread_id`）。

配置步骤：

1. 在 @BotFather 执行 `/setprivacy` → 选择你的 Bot → **Disable**（关闭 Group Privacy），否则 Bot 在群里收不到普通消息。
2. 修改 Privacy 后，需要**把 Bot 移出群再重新加入**才会生效。
3. 把 Bot 拉进群，发送 `/id` 可获取群 ID（始终可用）；管理员在群内发 `/allow` 即可授权该群，`/disallow` 取消；也可在私聊远程操作：`/allow -1001234567890`。`.env` 中 `ALLOWED_CHAT_IDS` 的静态群无法用 `/disallow` 移除，需改 `.env` 并重启。管理员还可用 `/allowuser <user_id>` 授权用户（也可 Reply 对方消息或 Reply 转发消息自动识别 ID），`/disallowuser` 取消，`/allowlist` 查看静态/动态名单，`/help` 按身份显示命令（管理员额外显示管理命令）；`.env` 中的 `ALLOWED_USER_IDS` 用户无法动态移除。名单（静态+动态的用户与群）全空 = 公开模式。另外，（可选）在 `.env` 设置 `ALLOWED_CHAT_IDS=-100xxxxxxxxxx` 限制只在该群响应（群 ID 可通过 @RawDataBot 等获取）。
4. 重启 Bot；在群里发一条受支持的链接测试。

## 2. 部署方式一：轻量单机（默认，推荐起步）

只需 Bot 本身，`DOUYIN_BACKEND=local`，无需额外服务。

### Python venv

```bash
git clone <repo> && cd tgvideobot
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env        # 至少填 BOT_TOKEN
python -m tgvideobot.main
```

系统依赖：`ffmpeg`（yt-dlp 合并音视频流必需）；YouTube 还需 `node` 或 `deno`（见排障）。

### Docker（一键 Docker Compose 部署，GHCR 镜像）

镜像 `ghcr.io/hdcola/tgvideobot:latest`（`linux/amd64` + `linux/arm64`）由 GitHub Actions 自动构建发布，无需本地构建：

```bash
cp .env.example .env        # 填 BOT_TOKEN
docker compose up -d
docker compose logs -f tgvideobot
```

镜像自带 `ffmpeg`、`ffprobe`、`nodejs` 与 `yt-dlp-ejs`（YouTube JS Challenge Solver），开箱即用。`./data` 挂载到 `/app/data`，持久化 `allowed_chats.json`、`allowed_users.json` 与 `downloads`。升级：`docker compose pull && docker compose up -d`。

## 3. 部署方式二：Local Bot API Server（突破 50MB → 2GB）

官方 Bot API 上传上限 50MB；自建 Local Bot API Server 可到 2000MB。

1. 在 <https://my.telegram.org> 申请 `TELEGRAM_API_ID` / `TELEGRAM_API_HASH`。
2. `.env`：
   ```env
   BOT_API_BASE_URL=http://telegram-bot-api:8081
   BOT_API_LOCAL_MODE=true
   TELEGRAM_API_ID=...
   TELEGRAM_API_HASH=...
   # MAX_UPLOAD_SIZE_MB 留空即自动为 2000
   ```
3. 一键启动（连同 Local Bot API Server）：
   ```bash
   docker compose --profile local-api up -d
   ```
   `docker-compose.yml` 已让两个容器以同一路径 `/app/data/downloads` 共享下载目录（`./data/downloads`），Bot API 仅监听 `127.0.0.1:8081`。

> **共享卷必须同路径挂载**：`BOT_API_LOCAL_MODE=true` 时，Bot 把文件的本地**绝对路径**交给 Bot API Server 读取，因此两个容器里该路径必须完全一致，且 `DOWNLOAD_DIR`（`/app/data/downloads`）必须位于共享目录内，否则会报文件不存在。
>
> 切换到 Local Bot API 之前，建议先对官方服务器调用一次 `logOut`（Bot 只能同时注册在一个 Bot API 服务器上）。

## 4. 部署方式三：抖音 v5 sidecar（`DOUYIN_BACKEND=api`）

适用于方案 2 的分享页解析被风控/失效时，改由 [Douyin_TikTok_Download_API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API) **v5** 提供解析。

**为什么 v5 是多服务栈**：v5 把解析拆成 `api`（HTTP 接口）+ `worker`（异步任务），用 `postgres` 存数据/密钥、`redis` 做队列；启用 `browser` profile 后由 `browser-rpc` 无头浏览器自行获取游客身份，因此**不需要手动提供抖音 cookie**。这些服务缺一不可，所以本仓库不内置，需在它自己的目录中运行。

**关于 v4**：旧镜像 `V4.1.2` 内置的 cookie 已过期，抖音返回 403，开箱不可用，请使用 v5。

步骤：

```bash
git clone https://github.com/Evil0ctal/Douyin_TikTok_Download_API && cd Douyin_TikTok_Download_API
# 按其 docker/README.md 写 .env，并加入 DTK_BROWSER_RPC_URL=http://browser-rpc:9000
COMPOSE_ENV_FILES=.env docker compose -p dtk -f docker/compose.yml --profile browser up -d --build
```

1. 从 api 日志取 setup token，打开 `http://127.0.0.1:8000/setup?token=<token>` 创建管理员。
2. 在控制台 API keys 中创建 key，scope 选 `douyin:read`。**`DOUYIN_API_KEY` 就是在你自己部署的 v5 实例里生成的本地鉴权密钥**（形如 `dtk_...`），不是任何第三方账号凭据。
3. Bot 的 `.env`：
   ```env
   DOUYIN_BACKEND=api
   DOUYIN_API_URL=http://127.0.0.1:8000      # Bot 在容器内可用 http://host.docker.internal:8000，或与 sidecar 同 docker 网络用 http://api:8000
   DOUYIN_API_KEY=dtk_xxx
   ```
4. 重启 Bot。sidecar 建议只绑定回环地址，不要暴露公网。

## 5. 快速检查与排障

- **ffmpeg**：`ffmpeg -version`。缺失会导致 yt-dlp 无法合并音视频（Docker 镜像已内置）。
- **YouTube / JS 挑战**：需要 `node` 或 `deno` 在 PATH（`node -v` / `deno --version`），并安装 `yt-dlp-ejs`（`pip install -U yt-dlp yt-dlp-ejs`，随依赖通常已安装）。可用 `YTDLP_JS_RUNTIMES=node:/usr/local/bin/node` 显式指定。临时 403 可调大 `YTDLP_RETRIES`；仍失败再提供 `YTDLP_COOKIES_FILE`。
- **抖音失败**：先看日志里 `Downloader <name> failed ...` 行，确认是哪一级失败。`local` 失败多为分享页结构变化或风控，可切 `api`；`api` 失败检查 `DOUYIN_API_URL` 可达、key 的 scope 是否为 `douyin:read`、`docker compose -p dtk logs api worker browser-rpc`。
- **提示文件过大**：检查 `MAX_UPLOAD_SIZE_MB` 与是否启用了 Local Bot API（50 vs 2000）。
- **Local Bot API 报文件不存在**：确认两容器共享卷路径一致、`DOWNLOAD_DIR` 在共享卷内。
- **Bot 无响应**：检查 `BOT_TOKEN`、`ALLOWED_USER_IDS`，Bot 在发 `/status` 可看队列状态。
- **查看日志**：Docker `docker compose logs -f tgvideobot`；venv 直接看终端输出。
- **运行测试**：`pytest`。
