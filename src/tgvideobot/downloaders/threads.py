from __future__ import annotations

import asyncio
import html
import logging
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse, urlunparse

import httpx

from ..models import (
    DownloadError,
    FileTooLargeError,
    MediaItem,
    MediaResult,
    NoFallbackDownloadError,
    ProgressCallback,
)

log = logging.getLogger(__name__)

_HOSTS = ("threads.com", "threads.net")
_RETRIES = 3
# facebookexternalhit gets full OpenGraph / embed HTML without cookies (desktop UAs only get an SPA shell).
_UA = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uagent.php)"
_FALLBACK_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
_HANDLE_PATH_RE = re.compile(r"^/@(?P<handle>[A-Za-z0-9._]+)(?:/|$)")
_TITLE_RE = re.compile(r"^(?P<name>.*?)\s*\(@(?P<handle>[A-Za-z0-9._]+)\)")
_UNAVAILABLE_MSG = "该 Threads 帖子不公开、已删除或暂不可用。"
_VOID = {"img", "br", "source", "meta", "link", "input", "hr", "area", "base", "col", "wbr"}


def _host_ok(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return any(host == h or host.endswith("." + h) for h in _HOSTS)


class _OGParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.og: dict[str, list[str]] = {}

    def handle_starttag(self, tag, attrs):
        if tag != "meta":
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        key = (a.get("property") or a.get("name") or "").lower()
        if key.startswith("og:") and a.get("content"):
            self.og.setdefault(key, []).append(a["content"])


def parse_opengraph(doc: str) -> dict[str, list[str]]:
    p = _OGParser()
    try:
        p.feed(doc)
        p.close()
    except Exception:  # malformed HTML: keep what we got
        pass
    return p.og


class _EmbedParser(HTMLParser):
    """Parse the public ``/embed`` page: full caption text, <video><source>, media <img>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, str]] = []
        self.text_parts: list[str] = []
        self.videos: list[str] = []
        self.images: list[str] = []

    def _in(self, needle: str) -> bool:
        return any(needle in c for _, c in self.stack)

    def _open(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        cls = a.get("class", "")
        if tag == "source" and a.get("src", "").startswith(("http://", "https://")) and self._in("MediaContainer"):
            self.videos.append(a["src"])
        elif tag == "img" and a.get("src", "").startswith(("http://", "https://")) \
                and self._in("MediaContainer") and not self._in("AvatarContainer"):
            self.images.append(a["src"])
        elif tag == "br" and self._in("BodyTextContainer"):
            self.text_parts.append("\n")
        return cls

    def handle_starttag(self, tag, attrs):
        cls = self._open(tag, attrs)
        if tag not in _VOID:
            self.stack.append((tag, cls))

    def handle_startendtag(self, tag, attrs):
        self._open(tag, attrs)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if self._in("BodyTextContainer"):
            self.text_parts.append(data)


def parse_embed(doc: str) -> dict:
    p = _EmbedParser()
    try:
        p.feed(doc)
        p.close()
    except Exception:
        pass
    text = "".join(p.text_parts).strip()
    return {"text": text or None, "videos": p.videos, "images": p.images}


def handle_from_url(url: str) -> Optional[str]:
    try:
        m = _HANDLE_PATH_RE.match(unquote(urlparse(url).path))
    except ValueError:
        return None
    return m.group("handle") if m else None


def clean_post_url(url: str) -> str:
    """Drop tracking query/fragment (xmt, slof, ...) from a post URL."""
    u = urlparse(url)
    return urlunparse((u.scheme or "https", u.netloc, u.path, "", "", ""))


def _dim(v: Optional[str]) -> Optional[int]:
    return int(v) if v and v.isdigit() else None


class ThreadsDownloader:
    """Threads (threads.com / threads.net), no cookies.

    Post metadata comes from OpenGraph; the public ``/embed`` page supplies the full caption
    and the real video / image URLs (OpenGraph never carries ``og:video``).
    """

    name = "threads"

    def __init__(self, client: Optional[httpx.AsyncClient] = None):
        self._client = client
        self._timeout = httpx.Timeout(connect=15.0, read=30.0, write=30.0, pool=30.0)

    def can_handle(self, url: str) -> bool:
        return _host_ok(url)

    async def download(
        self,
        url: str,
        out_dir: Path,
        progress_cb: Optional[ProgressCallback] = None,
        max_file_bytes: Optional[int] = None,
    ) -> MediaResult:
        if not self.can_handle(url):
            raise DownloadError(f"not a Threads URL: {url}")
        out_dir.mkdir(parents=True, exist_ok=True)
        own = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._timeout, follow_redirects=True)
        try:
            final_url, og = await self._fetch_og(client, url)
            return await self._build(client, final_url, og, out_dir, max_file_bytes)
        finally:
            if own:
                await client.aclose()

    async def _retry(self, what: str, fn):
        last: Exception | None = None
        for attempt in range(_RETRIES):
            try:
                return await fn()
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = e
                if attempt < _RETRIES - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
        raise DownloadError(f"threads {what} failed: {type(last).__name__}: {last}")

    async def _get_page(self, client: httpx.AsyncClient, url: str, ua: str) -> httpx.Response:
        async def go() -> httpx.Response:
            return await client.get(
                url, headers={"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9"},
                timeout=self._timeout, follow_redirects=True,
            )
        return await self._retry("request", go)

    async def _fetch_og(self, client: httpx.AsyncClient, url: str) -> tuple[str, dict[str, list[str]]]:
        resp = None
        og: dict[str, list[str]] = {}
        for ua in (_UA, _FALLBACK_UA):
            resp = await self._get_page(client, url, ua)
            if resp.status_code == 200:
                og = parse_opengraph(resp.text)
                if og.get("og:description") or og.get("og:image") or og.get("og:video"):
                    break
        if resp is None or resp.status_code != 200:
            raise DownloadError(f"threads HTTP {resp.status_code if resp else '?'}")
        if not og:
            raise DownloadError("threads page has no OpenGraph data")
        return str(resp.url), og

    async def _fetch_embed(self, client: httpx.AsyncClient, post_url: str) -> dict:
        """Best effort: any failure just means we fall back to OpenGraph data."""
        embed_url = post_url.rstrip("/") + "/embed"
        for ua in (_UA, _FALLBACK_UA):
            try:
                resp = await self._get_page(client, embed_url, ua)
            except DownloadError as e:
                log.warning("threads embed fetch failed: %s", e)
                continue
            if resp.status_code != 200:
                continue
            if "thread not available" in resp.text.lower():
                raise NoFallbackDownloadError(_UNAVAILABLE_MSG)
            emb = parse_embed(resp.text)
            if emb["videos"] or emb["images"] or emb["text"]:
                return emb
        return {"text": None, "videos": [], "images": []}

    async def _build(self, client, final_url: str, og: dict, out_dir: Path, max_file_bytes) -> MediaResult:
        def first(*keys):
            for k in keys:
                if og.get(k):
                    return og[k][0]
            return None

        title = html.unescape(first("og:title") or "").strip()
        handle = handle_from_url(final_url) or handle_from_url(first("og:url") or "")
        name = None
        m = _TITLE_RE.match(title)
        if m:
            name = m.group("name").strip() or None
            handle = handle or m.group("handle")
        author = author_url = None
        if handle:
            author = f"{name} (@{handle})" if name and name != handle else f"@{handle}"
            author_url = f"https://www.threads.com/@{handle}"
        og_text = html.unescape(first("og:description") or "").strip() or None
        src = first("og:url") or final_url
        source_url = clean_post_url(src) if _host_ok(src) else clean_post_url(final_url)

        emb = await self._fetch_embed(client, source_url)
        text = emb["text"] or og_text
        result = MediaResult(
            title=(text or title or "")[:200] or None,
            source=self.name,
            text=text,
            author=author,
            author_url=author_url,
            source_url=source_url,
        )
        post_id = Path(urlparse(source_url).path).name or "post"

        def ok(u: str) -> bool:
            return u.lower().startswith(("http://", "https://"))

        videos = [html.unescape(u) for u in
                  emb["videos"] + og.get("og:video:secure_url", []) + og.get("og:video", []) if ok(u)]
        if videos:
            dest = out_dir / f"threads_{post_id}.mp4"
            await self._stream(client, videos[0], dest, max_file_bytes, result.title)
            result.items.append(MediaItem(
                path=dest,
                width=_dim(first("og:video:width")),
                height=_dim(first("og:video:height")),
                kind="video",
            ))
        else:
            # embed images are the real post media; og:image is only an avatar / share card
            urls = emb["images"] or og.get("og:image", [])
            seen: list[str] = []
            for u in urls:
                u = html.unescape(u)
                if ok(u) and u not in seen:
                    seen.append(u)
            for i, purl in enumerate(seen, 1):
                ext = Path(urlparse(purl).path).suffix
                if not re.fullmatch(r"\.(jpe?g|png|webp|gif)", ext, re.I):
                    ext = ".jpg"
                dest = out_dir / f"threads_{post_id}_{i:02d}{ext}"
                try:
                    await self._stream(client, purl, dest, max_file_bytes, result.title)
                except FileTooLargeError as e:
                    log.warning("threads image too large, skipped %s: %s", purl, e)
                    continue
                except DownloadError as e:
                    log.warning("threads image failed %s: %s", purl, e)
                    continue
                single = len(seen) == 1 and not emb["images"]
                result.items.append(MediaItem(
                    path=dest,
                    width=_dim(first("og:image:width")) if single else None,
                    height=_dim(first("og:image:height")) if single else None,
                    kind="photo",
                ))
        if not result.items and not result.text:
            if not handle:  # share link resolved to an empty `@/post/...` shell
                raise NoFallbackDownloadError(_UNAVAILABLE_MSG)
            raise DownloadError("threads post has no text and no media")
        return result

    async def _stream(self, client, media_url: str, dest: Path, max_file_bytes, title) -> None:
        async def once() -> None:
            async with client.stream(
                "GET", media_url, headers={"User-Agent": _UA}, timeout=self._timeout,
            ) as resp:
                if resp.status_code != 200:
                    raise DownloadError(f"media HTTP {resp.status_code}")
                total = int(resp.headers.get("content-length") or 0)
                if max_file_bytes and total > max_file_bytes:
                    raise FileTooLargeError(total, max_file_bytes, title=title, is_estimate=True)
                done = 0
                try:
                    with dest.open("wb") as f:
                        async for chunk in resp.aiter_bytes(65536):
                            done += len(chunk)
                            if max_file_bytes and done > max_file_bytes:
                                raise FileTooLargeError(done, max_file_bytes, title=title)
                            f.write(chunk)
                except BaseException:
                    dest.unlink(missing_ok=True)
                    raise

        await self._retry("media download", once)
