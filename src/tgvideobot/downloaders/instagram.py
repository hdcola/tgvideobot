from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse

import httpx

from ..models import DownloadError, FileTooLargeError, MediaItem, MediaResult, ProgressCallback

log = logging.getLogger(__name__)

_RETRIES = 3
# A full desktop Chrome UA gets a page WITHOUT contextJSON; the bare UA gets the full embed.
_UA = "Mozilla/5.0"
# Only /p/<shortcode> image posts; /reel/, /tv/, /stories/ ... stay with yt-dlp.
_PATH_RE = re.compile(r"^/(?:[A-Za-z0-9._]+/)?p/(?P<code>[A-Za-z0-9_-]+)/?")
_VIDEO_MSG = "Instagram post contains video, falling back to yt-dlp"
_CTX_KEY = '"contextJSON":'


def _host_ok(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host in ("instagram.com", "instagr.am") or host.endswith(".instagram.com")


def shortcode_from_url(url: str) -> Optional[str]:
    if not _host_ok(url):
        return None
    try:
        m = _PATH_RE.match(unquote(urlparse(url).path))
    except ValueError:
        return None
    return m.group("code") if m else None


def parse_context(doc: str) -> dict:
    """Extract ``shortcode_media`` from the embed page's ``"contextJSON":"<escaped json>"``."""
    i = doc.find(_CTX_KEY)
    if i < 0:
        raise DownloadError("instagram embed has no contextJSON")
    try:
        raw, _ = json.JSONDecoder().raw_decode(doc[i + len(_CTX_KEY):].lstrip())
        ctx = json.loads(raw) if isinstance(raw, str) else raw
        media = ctx["gql_data"]["shortcode_media"]
    except (ValueError, KeyError, TypeError) as e:
        raise DownloadError(f"instagram contextJSON parse failed: {type(e).__name__}: {e}") from e
    if not isinstance(media, dict):
        raise DownloadError("instagram contextJSON has no shortcode_media")
    return media


class InstagramDownloader:
    """Instagram ``/p/`` image posts (single image or all-photo carousel), no cookies.

    Uses the public ``/embed/captioned/`` page. Any video content raises DownloadError so
    the registry falls back to yt-dlp.
    """

    name = "instagram"

    def __init__(self, client: Optional[httpx.AsyncClient] = None):
        self._client = client
        self._timeout = httpx.Timeout(connect=15.0, read=30.0, write=30.0, pool=30.0)

    def can_handle(self, url: str) -> bool:
        return shortcode_from_url(url) is not None

    async def download(
        self,
        url: str,
        out_dir: Path,
        progress_cb: Optional[ProgressCallback] = None,
        max_file_bytes: Optional[int] = None,
    ) -> MediaResult:
        code = shortcode_from_url(url)
        if not code:
            raise DownloadError(f"not an Instagram post URL: {url}")
        out_dir.mkdir(parents=True, exist_ok=True)
        own = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._timeout, follow_redirects=True)
        try:
            media = await self._fetch_media(client, code)
            return await self._build(client, code, media, out_dir, max_file_bytes)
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
        raise DownloadError(f"instagram {what} failed: {type(last).__name__}: {last}")

    async def _fetch_media(self, client: httpx.AsyncClient, code: str) -> dict:
        embed_url = f"https://www.instagram.com/p/{code}/embed/captioned/"

        async def go() -> httpx.Response:
            return await client.get(
                embed_url, headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"},
                timeout=self._timeout, follow_redirects=True,
            )

        resp = await self._retry("embed request", go)
        if resp.status_code != 200:
            raise DownloadError(f"instagram embed HTTP {resp.status_code}")
        return parse_context(resp.text)

    async def _build(self, client, code: str, media: dict, out_dir: Path, max_file_bytes) -> MediaResult:
        typename = media.get("__typename")
        if typename == "GraphVideo" or media.get("is_video"):
            raise DownloadError(_VIDEO_MSG)
        if typename == "GraphSidecar":
            nodes = [e.get("node") or {} for e in (media.get("edge_sidecar_to_children") or {}).get("edges") or []]
        elif typename == "GraphImage":
            nodes = [media]
        else:
            raise DownloadError(f"instagram unsupported media type: {typename}")
        if any(n.get("is_video") or n.get("__typename") == "GraphVideo" for n in nodes):
            raise DownloadError(_VIDEO_MSG)

        urls: list[str] = []
        for n in nodes:
            u = n.get("display_url")
            if isinstance(u, str) and u.startswith(("http://", "https://")) and u not in urls:
                urls.append(u)
        if not urls:
            raise DownloadError("instagram post has no images")

        owner = media.get("owner") or {}
        username = owner.get("username")
        full_name = (owner.get("full_name") or "").strip()
        author = author_url = None
        if username:
            author = f"{full_name} (@{username})" if full_name and full_name != username else f"@{username}"
            author_url = f"https://www.instagram.com/{username}/"
        text = None
        try:
            text = (media["edge_media_to_caption"]["edges"][0]["node"]["text"] or "").strip() or None
        except (KeyError, IndexError, TypeError):
            pass
        source_url = f"https://www.instagram.com/p/{code}/"
        result = MediaResult(
            title=(text or "")[:200] or None, source=self.name, text=text,
            author=author, author_url=author_url, source_url=source_url,
        )
        dims = {(n.get("display_url")): n.get("dimensions") or {} for n in nodes}
        for i, u in enumerate(urls, 1):
            ext = Path(urlparse(u).path).suffix
            if not re.fullmatch(r"\.(jpe?g|png|webp)", ext, re.I):
                ext = ".jpg"
            dest = out_dir / f"instagram_{code}_{i:02d}{ext}"
            try:
                await self._stream(client, u, dest, max_file_bytes, result.title)
            except FileTooLargeError as e:
                log.warning("instagram image too large, skipped %s: %s", u, e)
                continue
            except DownloadError as e:
                log.warning("instagram image failed %s: %s", u, e)
                continue
            d = dims.get(u, {})
            result.items.append(MediaItem(
                path=dest, width=d.get("width"), height=d.get("height"), kind="photo",
            ))
        if not result.items:
            raise DownloadError("instagram: no images could be downloaded")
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
