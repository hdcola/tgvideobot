from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx

from ..models import DownloadError, FileTooLargeError, MediaItem, MediaResult, ProgressCallback

log = logging.getLogger(__name__)

_HOSTS = {"x.com", "twitter.com", "mobile.twitter.com", "www.x.com", "www.twitter.com"}
_STATUS_RE = re.compile(r"^/(?:(?P<user>[^/]+)|i(?:/web)?)/status(?:es)?/(?P<id>\d+)")
API_BASE = "https://api.fxtwitter.com"
_RETRIES = 3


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
        media = tweet.get("media") or {}
        videos = media.get("videos") or []
        photos = media.get("photos") or []
        if videos:
            v = videos[0]
            dest = out_dir / f"{tid}.mp4"
            await self._stream(client, v["url"], dest, max_file_bytes, result.title)
            result.items.append(
                MediaItem(
                    path=dest,
                    width=v.get("width"),
                    height=v.get("height"),
                    duration=v.get("duration"),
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
