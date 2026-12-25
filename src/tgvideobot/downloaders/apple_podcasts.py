from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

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

_HOST = "podcasts.apple.com"
_RETRIES = 3
_LOOKUP_URL = "https://itunes.apple.com/lookup"
_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
_ID_RE = re.compile(r"/id(\d+)")
_COUNTRY_RE = re.compile(r"^/([a-z]{2})(?:/|$)", re.I)
_NEED_EPISODE_MSG = "请发送 Apple Podcasts 的具体单集链接（含 ?i= 参数）。"
_EXT_BY_TYPE = {
    "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/m4a": ".m4a", "audio/aac": ".m4a",
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/ogg": ".ogg", "audio/wav": ".wav",
}


def _host_ok(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host == _HOST or host.endswith("." + _HOST)


def parse_podcast_url(url: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """(show_id, country, episode_id) extracted from an Apple Podcasts URL."""
    p = urlparse(url)
    m = _ID_RE.search(p.path)
    c = _COUNTRY_RE.match(p.path)
    q = parse_qs(p.query).get("i", [None])[0]
    ep = q if q and q.isdigit() else None
    return (m.group(1) if m else None, c.group(1).lower() if c else None, ep)


class ApplePodcastsDownloader:
    name = "apple-podcasts"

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
            raise DownloadError(f"not an Apple Podcasts URL: {url}")
        show_id, country, episode_id = parse_podcast_url(url)
        if not episode_id:
            raise NoFallbackDownloadError(_NEED_EPISODE_MSG)
        if not show_id:
            raise DownloadError("apple podcasts: show id not found in URL")
        out_dir.mkdir(parents=True, exist_ok=True)
        own = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._timeout, follow_redirects=True)
        try:
            ep = await self._lookup(client, show_id, country, int(episode_id))
            return await self._build(client, ep, url, episode_id, out_dir, max_file_bytes)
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
        raise DownloadError(f"apple podcasts {what} failed: {type(last).__name__}: {last}")

    async def _lookup_once(self, client, show_id: str, country: Optional[str], episode_id: int) -> Optional[dict]:
        params = {"id": show_id, "entity": "podcastEpisode", "limit": "200"}
        if country:
            params["country"] = country

        async def go() -> httpx.Response:
            return await client.get(_LOOKUP_URL, params=params, headers={"User-Agent": _UA}, timeout=self._timeout)

        resp = await self._retry("lookup", go)
        if resp.status_code != 200:
            raise DownloadError(f"iTunes lookup HTTP {resp.status_code}")
        try:
            results = resp.json().get("results") or []
        except ValueError as e:
            raise DownloadError(f"iTunes lookup returned invalid JSON: {e}")
        for r in results:
            if r.get("trackId") == episode_id and r.get("episodeUrl"):
                return r
        return None

    async def _lookup(self, client, show_id: str, country: Optional[str], episode_id: int) -> dict:
        ep = await self._lookup_once(client, show_id, country or "us", episode_id)
        if ep is None:  # not in that storefront (or beyond the first 200): retry without country
            ep = await self._lookup_once(client, show_id, None, episode_id)
        if ep is None:
            raise DownloadError(f"apple podcasts: episode {episode_id} not found in iTunes lookup")
        return ep

    async def _build(self, client, ep: dict, url: str, episode_id: str, out_dir: Path, max_file_bytes) -> MediaResult:
        title = ep.get("trackName")
        audio_url = ep["episodeUrl"]
        dest = await self._download_audio(client, audio_url, out_dir, episode_id, max_file_bytes, title)
        thumb: Optional[Path] = None
        art = ep.get("artworkUrl600") or ep.get("artworkUrl160")
        if art:
            try:
                thumb = await self._download_thumb(client, art, out_dir / f"apple_podcasts_{episode_id}_cover.jpg")
            except Exception as e:
                log.warning("apple podcasts artwork failed %s: %s", art, e)
                thumb = None
        ms = ep.get("trackTimeMillis")
        return MediaResult(
            title=title,
            author=ep.get("collectionName"),
            text=(ep.get("description") or ep.get("shortDescription") or "").strip() or None,
            source_url=url,
            source=self.name,
            items=[MediaItem(
                path=dest,
                duration=(ms // 1000) if isinstance(ms, (int, float)) and ms else None,
                thumbnail=thumb,
                kind="audio",
            )],
        )

    async def _download_thumb(self, client, art_url: str, dest: Path) -> Path:
        async def go() -> httpx.Response:
            return await client.get(art_url, headers={"User-Agent": _UA}, timeout=self._timeout, follow_redirects=True)

        resp = await self._retry("artwork", go)
        if resp.status_code != 200 or not resp.content:
            raise DownloadError(f"artwork HTTP {resp.status_code}")
        dest.write_bytes(resp.content)
        return dest

    async def _download_audio(self, client, audio_url: str, out_dir: Path, episode_id: str, max_file_bytes, title) -> Path:
        # Pre-flight size check (HEAD); servers that reject HEAD are re-checked via the GET stream.
        if max_file_bytes:
            try:
                head = await client.head(audio_url, headers={"User-Agent": _UA}, timeout=self._timeout, follow_redirects=True)
                total = int(head.headers.get("content-length") or 0) if head.status_code == 200 else 0
            except (httpx.HTTPError, ValueError):
                total = 0
            if total > max_file_bytes:
                raise FileTooLargeError(total, max_file_bytes, title=title, is_estimate=True)

        holder: dict[str, Path] = {}

        async def once() -> None:
            async with client.stream(
                "GET", audio_url, headers={"User-Agent": _UA}, timeout=self._timeout, follow_redirects=True,
            ) as resp:
                if resp.status_code != 200:
                    raise DownloadError(f"audio HTTP {resp.status_code}")
                total = int(resp.headers.get("content-length") or 0)
                if max_file_bytes and total > max_file_bytes:
                    raise FileTooLargeError(total, max_file_bytes, title=title, is_estimate=True)
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                ext = _EXT_BY_TYPE.get(ctype)
                if not ext:
                    suffix = Path(urlparse(audio_url).path).suffix.lower()
                    ext = suffix if re.fullmatch(r"\.(m4a|mp3|aac|ogg|wav|mp4)", suffix) else ".m4a"
                dest = out_dir / f"apple_podcasts_{episode_id}{ext}"
                holder["p"] = dest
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

        await self._retry("audio download", once)
        dest = holder["p"]
        size = dest.stat().st_size
        if max_file_bytes and size > max_file_bytes:
            dest.unlink(missing_ok=True)
            raise FileTooLargeError(size, max_file_bytes, title=title)
        return dest
