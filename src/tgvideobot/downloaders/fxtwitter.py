from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx

from ..models import (
    ContentBlock,
    DownloadError,
    FileTooLargeError,
    MediaItem,
    MediaResult,
    ProgressCallback,
)

log = logging.getLogger(__name__)

_HOSTS = {"x.com", "twitter.com", "mobile.twitter.com", "www.x.com", "www.twitter.com"}
_STATUS_RE = re.compile(r"^/(?:(?P<user>[^/]+)|i(?:/web)?)/status(?:es)?/(?P<id>\d+)")
API_BASE = "https://api.fxtwitter.com"
_RETRIES = 3
MAX_ARTICLE_PHOTOS = 10
MAX_ARTICLE_TEXT_CHARS = 30000  # per-RichMessage budget (see bot.split_article_blocks)
MAX_ARTICLE_PARTS = 3
MAX_TOTAL_ARTICLE_CHARS = MAX_ARTICLE_TEXT_CHARS * MAX_ARTICLE_PARTS
TRUNCATION_NOTICE = "…（全文请点下方原帖查看）"
DIVIDER_TEXT = "———"
_MATH_RE = re.compile(r"\\\[(.+?)\\\]|\$\$(.+?)\$\$", re.DOTALL)
_TABLE_SEP_CELL = re.compile(r"^:?-{1,}:?$")
MAX_COMPAT_LEVEL = 41  # H.264 level 4.1; higher breaks many mobile / Telegram hardware decoders
_DIM_RE = re.compile(r"/(\d+)x(\d+)/")


async def _probe_video_compat(path: Path) -> Optional[dict]:
    """ffprobe the first video stream. Returns {"compatible": bool, "codec", "pix_fmt", "level",
    "profile"} or None when ffprobe is unavailable / fails (caller then leaves the file alone)."""
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            exe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name,profile,level,pix_fmt",
            "-of", "json", str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        st = (json.loads(out or b"{}").get("streams") or [None])[0]
    except (OSError, ValueError):
        return None
    if not st:
        return None
    codec, pix, level = st.get("codec_name"), st.get("pix_fmt"), st.get("level")
    try:
        level = int(level)
    except (TypeError, ValueError):
        level = None
    ok = codec == "h264" and pix == "yuv420p" and level is not None and level <= MAX_COMPAT_LEVEL
    return {"compatible": ok, "codec": codec, "pix_fmt": pix, "level": level, "profile": st.get("profile")}


def _ffmpeg_compat_cmd(exe: str, src: Path, dst: Path) -> list[str]:
    return [exe, "-y", "-i", str(src), "-c:v", "libx264", "-profile:v", "high", "-level", "4.1",
            "-pix_fmt", "yuv420p", "-preset", "fast", "-crf", "23", "-c:a", "aac",
            "-movflags", "+faststart", str(dst)]


async def _transcode_compat(src: Path, dst: Path) -> bool:
    exe = shutil.which("ffmpeg")
    if not exe:
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            *_ffmpeg_compat_cmd(exe, src, dst),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        rc = await proc.wait()
    except OSError:
        return False
    return rc == 0 and dst.exists() and dst.stat().st_size > 0


def _alt_mp4_urls(video: dict, exclude: set[str]) -> list[str]:
    """MP4 candidates from fxtwitter `formats` (container/bitrate) or `variants` (content_type/bitrate),
    highest bitrate first, minus already-tried URLs."""
    cands: dict[str, int] = {}
    for f in video.get("formats") or []:
        if isinstance(f, dict) and f.get("container") == "mp4" and f.get("url"):
            cands[f["url"]] = int(f.get("bitrate") or 0)
    for f in video.get("variants") or []:
        if isinstance(f, dict) and f.get("content_type") == "video/mp4" and f.get("url"):
            cands.setdefault(f["url"], int(f.get("bitrate") or 0))
    return [u for u, _ in sorted(cands.items(), key=lambda kv: -kv[1]) if u not in exclude]


def _split_row(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)]


def _is_sep_row(line: str) -> bool:
    if "-" not in line:
        return False
    cells = _split_row(line)
    return bool(cells) and all(_TABLE_SEP_CELL.match(c) for c in cells)


def split_math_segments(text: str) -> list[tuple[str, str]]:
    """Split text on block LaTeX (\\[ ... \\] and $$ ... $$) into ("text"|"math", str) pieces.
    Delimiters are stripped; empty pieces are skipped. No formula -> [("text", text)]."""
    if not _MATH_RE.search(text):
        return [("text", text)]
    out: list[tuple[str, str]] = []
    pos = 0
    for m in _MATH_RE.finditer(text):
        pre = text[pos:m.start()].strip()
        if pre:
            out.append(("text", pre))
        expr = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
        if expr:
            out.append(("math", expr))
        pos = m.end()
    tail = text[pos:].strip()
    if tail:
        out.append(("text", tail))
    return out


def parse_markdown_segments(md: str) -> list[tuple[str, object]]:
    """Split markdown into [("text", str) | ("table", rows)]. A table needs a header row
    followed by a separator row (| --- | :---: |); rows are padded to equal width."""
    lines = md.splitlines()
    out: list[tuple[str, object]] = []
    buf: list[str] = []

    def flush():
        t = "\n".join(buf).strip()
        buf.clear()
        if t:
            out.append(("text", t))

    i = 0
    while i < len(lines):
        if "|" in lines[i] and i + 1 < len(lines) and "|" in lines[i + 1] and _is_sep_row(lines[i + 1]) \
                and not _is_sep_row(lines[i]):
            rows = [_split_row(lines[i])]
            i += 2
            while i < len(lines) and lines[i].strip() and "|" in lines[i]:
                if not _is_sep_row(lines[i]):
                    rows.append(_split_row(lines[i]))
                i += 1
            width = max(len(r) for r in rows)
            rows = [r + [""] * (width - len(r)) for r in rows]
            flush()
            out.append(("table", rows))
            continue
        buf.append(lines[i])
        i += 1
    flush()
    return out


def parse_status_url(url: str) -> Optional[tuple[str, str]]:
    """Return (user_or_i, tweet_id) for an x.com/twitter.com status link, else None."""
    try:
        u = urlparse(url)
    except ValueError:
        return None
    if (u.hostname or "").lower() not in _HOSTS:
        return None
    m = _STATUS_RE.match(u.path)
    if not m:
        return None
    return (m.group("user") or "i"), m.group("id")


class FxTwitterDownloader:
    """X/Twitter fallback using the public fxtwitter API (no cookies / guest token needed).

    Videos are streamed to disk; tweets without video but with photos yield photo items
    plus the tweet text/author/link so the bot can post an album and a rich text message.
    """

    name = "fxtwitter"

    def __init__(self, client: Optional[httpx.AsyncClient] = None, api_base: str = API_BASE):
        self._client = client
        self._api_base = api_base.rstrip("/")
        self._timeout = httpx.Timeout(30.0, connect=15.0)

    def can_handle(self, url: str) -> bool:
        return parse_status_url(url) is not None

    async def download(
        self,
        url: str,
        out_dir: Path,
        progress_cb: Optional[ProgressCallback] = None,
        max_file_bytes: Optional[int] = None,
    ) -> MediaResult:
        parsed = parse_status_url(url)
        if not parsed:
            raise DownloadError(f"not an X/Twitter status URL: {url}")
        user, tid = parsed
        out_dir.mkdir(parents=True, exist_ok=True)
        own = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._timeout, follow_redirects=True)
        try:
            tweet = await self._fetch_tweet(client, user, tid)
            return await self._build(client, tweet, tid, out_dir, max_file_bytes)
        finally:
            if own:
                await client.aclose()

    async def _get(self, client: httpx.AsyncClient, url: str, **kw) -> httpx.Response:
        last: Exception | None = None
        for attempt in range(_RETRIES):
            try:
                resp = await client.get(url, **kw)
                if resp.status_code >= 500 or resp.status_code == 429:
                    raise httpx.HTTPStatusError("transient", request=resp.request, response=resp)
                return resp
            except httpx.HTTPError as e:
                last = e
                if attempt < _RETRIES - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
        raise DownloadError(f"fxtwitter request failed: {last}")

    async def _fetch_tweet(self, client: httpx.AsyncClient, user: str, tid: str) -> dict:
        resp = await self._get(client, f"{self._api_base}/{user}/status/{tid}", timeout=self._timeout)
        if resp.status_code != 200:
            raise DownloadError(f"fxtwitter HTTP {resp.status_code}")
        try:
            tweet = resp.json()["tweet"]
        except (ValueError, KeyError, TypeError) as e:
            raise DownloadError(f"fxtwitter returned an unexpected payload: {e}") from None
        if not isinstance(tweet, dict):
            raise DownloadError("fxtwitter returned an unexpected payload")
        return tweet

    async def _build(self, client, tweet: dict, tid: str, out_dir: Path, max_file_bytes) -> MediaResult:
        author = tweet.get("author") or {}
        text = (tweet.get("text") or "").strip() or None
        name = author.get("name") or author.get("screen_name")
        sn = author.get("screen_name")
        result = MediaResult(
            title=(text or "")[:200] or None,
            source=self.name,
            text=text,
            author=f"{name} (@{sn})" if name and sn and name != sn else (name or None),
            author_url=author.get("url") or (f"https://x.com/{sn}" if sn else None),
            source_url=tweet.get("url") or f"https://x.com/i/status/{tid}",
        )
        article = tweet.get("article")
        if isinstance(article, dict) and article:
            return await self._parse_article(client, tweet, article, result, tid, out_dir, max_file_bytes)
        media = tweet.get("media") or {}
        videos = media.get("videos") or []
        photos = media.get("photos") or []
        if videos:
            v = videos[0]
            dest = out_dir / f"{tid}.mp4"
            await self._stream(client, v["url"], dest, max_file_bytes, result.title)
            width, height = v.get("width"), v.get("height")
            width, height = await self._ensure_compat(
                client, v, dest, max_file_bytes, result.title, width, height)
            thumb = await self._fetch_thumbnail(client, v.get("thumbnail_url"), out_dir, tid)
            result.items.append(
                MediaItem(
                    path=dest,
                    width=width,
                    height=height,
                    duration=v.get("duration"),
                    thumbnail=thumb,
                    kind="video",
                )
            )
        elif photos:
            for i, p in enumerate(photos, 1):
                purl = p["url"]
                ext = Path(urlparse(purl).path).suffix or ".jpg"
                dest = out_dir / f"{tid}_{i:02d}{ext}"
                await self._stream(client, purl, dest, max_file_bytes, result.title)
                result.items.append(
                    MediaItem(path=dest, width=p.get("width"), height=p.get("height"), kind="photo")
                )
        elif not text:
            raise DownloadError("tweet has no media and no text")
        return result

    async def _fetch_thumbnail(self, client, url, out_dir: Path, tid: str) -> Optional[Path]:
        if not url:
            return None
        ext = Path(urlparse(url).path).suffix or ".jpg"
        dest = out_dir / f"{tid}_thumb{ext}"
        try:
            await self._stream(client, url, dest, None, None)
        except (DownloadError, FileTooLargeError) as e:
            log.warning("x video thumbnail failed %s: %s", url, e)
            return None
        return dest

    async def _ensure_compat(self, client, video: dict, dest: Path, max_file_bytes, title, width, height):
        """Make sure the downloaded mp4 is H.264 <= L4.1 yuv420p. Prefer another (lower-bitrate) mp4
        variant; fall back to an ffmpeg transcode. Never raises on failure: keeps what we have."""
        info = await _probe_video_compat(dest)
        if info is None or info["compatible"]:
            return width, height
        log.info("x video %s not playback-compatible (%s); looking for alternatives", dest.name, info)
        tried = {video.get("url")}
        for alt in _alt_mp4_urls(video, tried):
            tmp = dest.with_name(dest.stem + ".alt.mp4")
            try:
                await self._stream(client, alt, tmp, max_file_bytes, title)
            except (DownloadError, FileTooLargeError) as e:
                log.warning("x alternative variant failed %s: %s", alt, e)
                tmp.unlink(missing_ok=True)
                continue
            alt_info = await _probe_video_compat(tmp)
            if alt_info is not None and alt_info["compatible"]:
                tmp.replace(dest)
                m = _DIM_RE.search(alt)
                return (int(m.group(1)), int(m.group(2))) if m else (width, height)
            tmp.unlink(missing_ok=True)
        tmp = dest.with_name(dest.stem + ".tc.mp4")
        if await _transcode_compat(dest, tmp):
            size = tmp.stat().st_size
            if max_file_bytes and size > max_file_bytes:
                log.warning("x video transcode too large (%d > %d); keeping original", size, max_file_bytes)
                tmp.unlink(missing_ok=True)
            else:
                tmp.replace(dest)
        else:
            log.warning("x video ffmpeg transcode failed; keeping original %s", dest.name)
            tmp.unlink(missing_ok=True)
        return width, height

    @staticmethod
    def _entity_map(raw) -> dict[str, dict]:
        """Normalise Draft.js entityMap (dict or list of {key, value}) to {str(key): entity}."""
        out: dict[str, dict] = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(v, dict):
                    out[str(k)] = v
        elif isinstance(raw, list):
            for i, e in enumerate(raw):
                if isinstance(e, dict) and isinstance(e.get("value"), dict):
                    out[str(e.get("key", i))] = e["value"]
        return out

    @staticmethod
    def _media_url(entry) -> Optional[tuple[str, Optional[int], Optional[int]]]:
        info = (entry or {}).get("media_info") or {}
        u = info.get("original_img_url") or info.get("url")
        if not u:
            return None
        return u, info.get("original_img_width"), info.get("original_img_height")

    async def _article_photo(self, client, url_info, items, out_dir, tid, max_file_bytes, title) -> Optional[ContentBlock]:
        url, w, h = url_info
        ext = Path(urlparse(url).path).suffix or ".jpg"
        dest = out_dir / f"{tid}_a{len(items) + 1:02d}{ext}"
        try:
            await self._stream(client, url, dest, max_file_bytes, title)
        except (DownloadError, FileTooLargeError) as e:
            log.warning("x article image failed %s: %s", url, e)
            return None
        items.append(MediaItem(path=dest, width=w, height=h, kind="photo"))
        return ContentBlock(kind="photo", photo_index=len(items) - 1)

    async def _parse_article(self, client, tweet, article, result, tid, out_dir, max_file_bytes) -> MediaResult:
        """X Article (Draft.js) -> ordered ContentBlocks, same shape as the WeChat article path."""
        title = (article.get("title") or "").strip() or result.title
        media_by_id: dict[str, dict] = {}
        for m in article.get("media_entities") or []:
            if isinstance(m, dict) and m.get("media_id") is not None:
                media_by_id[str(m["media_id"])] = m
        content = article.get("content") or {}
        entities = self._entity_map(content.get("entityMap"))
        items: list[MediaItem] = []
        blocks: list[ContentBlock] = []
        texts: list[str] = []
        budget = MAX_TOTAL_ARTICLE_CHARS - len(TRUNCATION_NOTICE)
        used = 0
        truncated = False

        cover = (article.get("cover_media") or {})
        cover_info = self._media_url(cover) or (
            (cover["url"], None, None) if isinstance(cover.get("url"), str) and cover.get("url") else None
        )
        if cover_info:
            b = await self._article_photo(client, cover_info, items, out_dir, tid, max_file_bytes, title)
            if b:
                blocks.append(b)

        ol_n = 0
        for blk in content.get("blocks") or []:
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type") or "unstyled"
            if btype != "ordered-list-item":
                ol_n = 0
            if btype == "atomic":
                for rng in blk.get("entityRanges") or []:
                    ent = entities.get(str(rng.get("key")))
                    if not ent:
                        continue
                    et = ent.get("type")
                    data = ent.get("data") or {}
                    if et == "MEDIA":
                        if len(items) >= MAX_ARTICLE_PHOTOS:
                            continue
                        for mi in data.get("mediaItems") or []:
                            info = self._media_url(media_by_id.get(str(mi.get("mediaId"))))
                            if info and len(items) < MAX_ARTICLE_PHOTOS:
                                b = await self._article_photo(client, info, items, out_dir, tid, max_file_bytes, title)
                                if b:
                                    blocks.append(b)
                        continue
                    if et == "MARKDOWN":
                        segs = parse_markdown_segments((data.get("markdown") or "").strip())
                    elif et == "DIVIDER":
                        segs = [("divider", None)]
                    else:
                        continue
                    for skind, sval in segs:
                        if skind == "text":
                            truncated, used = self._add_text(blocks, texts, "paragraph", sval, used, budget)
                        elif skind == "table":
                            plain = "\n".join(" | ".join(r) for r in sval)
                            truncated, used = self._add_special(
                                blocks, texts, ContentBlock(kind="table", rows=sval), plain, used, budget)
                        else:
                            truncated, used = self._add_special(
                                blocks, texts, ContentBlock(kind="divider"), DIVIDER_TEXT, used, budget)
                        if truncated:
                            break
                    if truncated:
                        break
                if truncated:
                    break
                continue
            val = (blk.get("text") or "").strip()
            if not val:
                continue
            kind = "heading" if btype.startswith("header-") else "paragraph"
            if btype == "unordered-list-item":
                val = "• " + val
            elif btype == "ordered-list-item":
                ol_n += 1
                val = f"{ol_n}. {val}"
            truncated, used = self._add_text(blocks, texts, kind, val, used, budget)
            if truncated:
                break
        if truncated:
            blocks.append(ContentBlock(kind="paragraph", text=TRUNCATION_NOTICE))
            texts.append(TRUNCATION_NOTICE)
        result.title = title
        result.items = items
        result.blocks = blocks
        result.text = "\n\n".join(texts) or result.text
        if not blocks and not result.text:
            raise DownloadError("x article has no content")
        return result

    @staticmethod
    def _add_special(blocks, texts, block, plain, used, budget) -> tuple[bool, int]:
        cost = len(plain) + 1
        if used + cost > budget:
            return True, used
        blocks.append(block)
        texts.append(plain)
        return False, used + cost

    @staticmethod
    def _add_text(blocks, texts, kind, val, used, budget) -> tuple[bool, int]:
        if kind == "paragraph":
            segs = split_math_segments(val)
            if any(k == "math" for k, _ in segs):
                truncated = False
                for k, v in segs:
                    if k == "math":
                        truncated, used = FxTwitterDownloader._add_special(
                            blocks, texts, ContentBlock(kind="math", text=v), v, used, budget)
                    else:
                        truncated, used = FxTwitterDownloader._add_plain(blocks, texts, "paragraph", v, used, budget)
                    if truncated:
                        break
                return truncated, used
        return FxTwitterDownloader._add_plain(blocks, texts, kind, val, used, budget)

    @staticmethod
    def _add_plain(blocks, texts, kind, val, used, budget) -> tuple[bool, int]:
        cost = len(val) + 1
        if used + cost > budget:
            if used == 0:  # a single huge first paragraph: hard clip
                val = val[:budget].rstrip()
                blocks.append(ContentBlock(kind=kind, text=val))
                texts.append(val)
            return True, used
        blocks.append(ContentBlock(kind=kind, text=val))
        texts.append(val)
        return False, used + cost

    async def _stream(self, client, media_url: str, dest: Path, max_file_bytes, title) -> None:
        last: Exception | None = None
        for attempt in range(_RETRIES):
            try:
                async with client.stream("GET", media_url, timeout=self._timeout) as resp:
                    if resp.status_code >= 500:
                        raise httpx.HTTPStatusError("transient", request=resp.request, response=resp)
                    if resp.status_code != 200:
                        raise DownloadError(f"media HTTP {resp.status_code}")
                    total = int(resp.headers.get("content-length") or 0)
                    if max_file_bytes and total > max_file_bytes:
                        raise FileTooLargeError(total, max_file_bytes, title=title, is_estimate=True)
                    done = 0
                    with dest.open("wb") as f:
                        async for chunk in resp.aiter_bytes(65536):
                            done += len(chunk)
                            if max_file_bytes and done > max_file_bytes:
                                f.close()
                                dest.unlink(missing_ok=True)
                                raise FileTooLargeError(done, max_file_bytes, title=title)
                            f.write(chunk)
                return
            except httpx.HTTPError as e:
                last = e
                dest.unlink(missing_ok=True)
                if attempt < _RETRIES - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
        raise DownloadError(f"media download failed: {last}")
