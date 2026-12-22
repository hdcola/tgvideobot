from __future__ import annotations

import re
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx

from ..models import DownloadError, MediaItem, MediaResult, ProgressCallback
from .ytdlp import YtDlpDownloader

_DOUYIN_HOSTS = ("douyin.com", "iesdouyin.com")


def is_douyin_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in _DOUYIN_HOSTS)


class DouyinLocalDownloader:
    """Local Douyin adapter.

    Extension hook: override/replace `_fetch` to plug in a native parser.
    Currently delegates to yt-dlp (use YTDLP_COOKIES_FILE with fresh Douyin cookies).
    """

    name = "douyin-local"

    def __init__(self, cookies_file: Optional[str] = None, **ytdlp_kwargs):
        self._ytdlp = YtDlpDownloader(cookies_file=cookies_file, name=self.name, **ytdlp_kwargs)

    def can_handle(self, url: str) -> bool:
        return is_douyin_url(url)

    async def download(
        self,
        url: str,
        out_dir: Path,
        progress_cb: Optional[ProgressCallback] = None,
        max_file_bytes: Optional[int] = None,
    ) -> MediaResult:
        return await self._fetch(url, out_dir, progress_cb, max_file_bytes)

    async def _fetch(self, url, out_dir, progress_cb, max_file_bytes=None) -> MediaResult:
        return await self._ytdlp.download(url, out_dir, progress_cb, max_file_bytes=max_file_bytes)


class DouyinApiDownloader:
    """Plan-3 adapter: asks a standalone Douyin parsing API sidecar for a no-watermark URL.

    Expected sidecar contract: GET {api_url}/parse?url=<share url> ->
      {"video_url": "...", "title": "...", "cover": "...", "duration": 12.3,
       "width": 720, "height": 1280}
    """

    name = "douyin-api"

    def __init__(
        self,
        api_url: Optional[str],
        enabled: bool = True,
        client: Optional[httpx.AsyncClient] = None,
        timeout: float = 30.0,
    ):
        self.api_url = (api_url or "").rstrip("/")
        self.enabled = enabled
        self._client = client
        self._timeout = timeout

    def can_handle(self, url: str) -> bool:
        return self.enabled and bool(self.api_url) and is_douyin_url(url)

    async def download(
        self,
        url: str,
        out_dir: Path,
        progress_cb: Optional[ProgressCallback] = None,
        max_file_bytes: Optional[int] = None,
    ) -> MediaResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        own = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._timeout, follow_redirects=True)
        try:
            try:
                r = await client.get(f"{self.api_url}/parse", params={"url": url})
                r.raise_for_status()
                data = r.json()
            except (httpx.HTTPError, ValueError) as e:
                raise DownloadError(f"douyin api request failed: {e}") from e
            video_url = data.get("video_url")
            if not video_url:
                raise DownloadError("douyin api returned no video_url")
            title = data.get("title")
            safe = re.sub(r"[^\w.-]+", "_", str(data.get("id") or "douyin"))[:64]
            dest = out_dir / f"{safe}.mp4"
            try:
                async with client.stream("GET", video_url) as resp:
                    resp.raise_for_status()
                    total = int(resp.headers.get("content-length") or 0)
                    done = 0
                    with open(dest, "wb") as f:
                        async for chunk in resp.aiter_bytes(65536):
                            f.write(chunk)
                            done += len(chunk)
                            if progress_cb:
                                res = progress_cb({"downloaded_bytes": done, "total_bytes": total})
                                if hasattr(res, "__await__"):
                                    await res
            except httpx.HTTPError as e:
                dest.unlink(missing_ok=True)
                raise DownloadError(f"douyin video download failed: {e}") from e
            thumb = None
            if data.get("cover"):
                try:
                    cr = await client.get(data["cover"])
                    cr.raise_for_status()
                    thumb = out_dir / f"{safe}.jpg"
                    thumb.write_bytes(cr.content)
                except httpx.HTTPError:
                    thumb = None
            item = MediaItem(
                path=dest,
                width=data.get("width"),
                height=data.get("height"),
                duration=data.get("duration"),
                thumbnail=thumb,
            )
            return MediaResult(items=[item], title=title, source=self.name)
        finally:
            if own:
                await client.aclose()
