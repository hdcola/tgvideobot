from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx

from ..models import DownloadError, FileTooLargeError, MediaItem, MediaResult, ProgressCallback
from .ytdlp import YtDlpDownloader

log = logging.getLogger(__name__)

_DOUYIN_HOSTS = ("douyin.com", "iesdouyin.com")
_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
)
_SHARE_URL = "https://www.iesdouyin.com/share/video/{id}/"
_ROUTER_RE = re.compile(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", re.S)
_VIDEO_ID_RE = re.compile(r"/(?:video|note|slides)/(\d+)")


def is_douyin_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in _DOUYIN_HOSTS)


class DouyinLocalDownloader:
    """Local Douyin adapter (plan 2).

    Resolves the share link in-process: follow the short link with a mobile UA to
    iesdouyin.com/share/video/<id>, parse `window._ROUTER_DATA` embedded in the HTML
    (no cookies/msToken needed), turn the `playwm` URL into the no-watermark `play`
    URL and stream it to disk. Any parse/network failure is logged and falls back to
    yt-dlp (use YTDLP_COOKIES_FILE with fresh Douyin cookies). Captchas are never bypassed.
    """

    name = "douyin-local"

    def __init__(
        self,
        cookies_file: Optional[str] = None,
        client: Optional[httpx.AsyncClient] = None,
        timeout: float = 30.0,
        **ytdlp_kwargs,
    ):
        self._ytdlp = YtDlpDownloader(cookies_file=cookies_file, name=self.name, **ytdlp_kwargs)
        self._client = client
        self._timeout = timeout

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
        try:
            return await self._native_fetch(url, out_dir, progress_cb, max_file_bytes)
        except FileTooLargeError:
            raise
        except Exception as e:  # noqa: BLE001 - any native failure -> yt-dlp fallback
            log.warning("douyin native parse failed (%s: %s); falling back to yt-dlp", type(e).__name__, e)
            return await self._ytdlp.download(url, out_dir, progress_cb, max_file_bytes=max_file_bytes)

    async def _native_fetch(self, url, out_dir: Path, progress_cb, max_file_bytes) -> MediaResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        own = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._timeout, follow_redirects=True)
        try:
            info = await self._resolve(client, url)
            title = info["title"]
            est = info.get("size")
            if max_file_bytes and est and est > max_file_bytes:
                raise FileTooLargeError(est, max_file_bytes, title=title, is_estimate=True)
            safe = re.sub(r"[^\w.-]+", "_", info["id"])[:64]
            dest = out_dir / f"{safe}.mp4"
            try:
                await self._stream(client, info["video_url"], dest, progress_cb, max_file_bytes, title)
            except httpx.HTTPError as e:
                dest.unlink(missing_ok=True)
                raise DownloadError(f"douyin video download failed: {e}") from e
            thumb = None
            if info.get("cover"):
                try:
                    cr = await client.get(info["cover"], headers={"User-Agent": _MOBILE_UA})
                    cr.raise_for_status()
                    thumb = out_dir / f"{safe}.jpg"
                    thumb.write_bytes(cr.content)
                except httpx.HTTPError:
                    thumb = None
            item = MediaItem(
                path=dest,
                width=info.get("width"),
                height=info.get("height"),
                duration=info.get("duration"),
                thumbnail=thumb,
            )
            return MediaResult(items=[item], title=title, source=self.name)
        finally:
            if own:
                await client.aclose()

    async def _resolve(self, client: httpx.AsyncClient, url: str) -> dict:
        headers = {"User-Agent": _MOBILE_UA, "Referer": "https://www.douyin.com/"}
        try:
            r = await client.get(url, headers=headers)
            vid = _VIDEO_ID_RE.search(str(r.url))
            if vid is None:
                raise DownloadError(f"cannot extract video id from {r.url}")
            html = r.text
            if "_ROUTER_DATA" not in html or "/share/" not in str(r.url):
                r = await client.get(_SHARE_URL.format(id=vid.group(1)), headers=headers)
                html = r.text
        except httpx.HTTPError as e:
            raise DownloadError(f"douyin page request failed: {e}") from e
        m = _ROUTER_RE.search(html)
        if not m:
            hint = " (captcha/verification page?)" if re.search(r"captcha|verify", html[:5000], re.I) else ""
            raise DownloadError(f"no _ROUTER_DATA in share page{hint}")
        try:
            loader = json.loads(m.group(1))["loaderData"]
        except (ValueError, KeyError) as e:
            raise DownloadError(f"bad _ROUTER_DATA: {e}") from e
        res = next(
            (v["videoInfoRes"] for v in loader.values() if isinstance(v, dict) and "videoInfoRes" in v),
            None,
        )
        items = (res or {}).get("item_list") or []
        if not items:
            raise DownloadError(f"no item_list in share data (filter_list={(res or {}).get('filter_list')})")
        item = items[0]
        video = item.get("video") or {}
        urls = (video.get("play_addr") or {}).get("url_list") or []
        if not urls:
            raise DownloadError("no play_addr (image post or removed video?)")
        video_url = urls[0].replace("/playwm/", "/play/")
        dur = video.get("duration")
        size = (video.get("play_addr") or {}).get("data_size")
        cover = next(iter((video.get("cover") or {}).get("url_list") or []), None)
        return {
            "id": str(item.get("aweme_id") or vid.group(1)),
            "title": item.get("desc") or None,
            "video_url": video_url,
            "cover": cover,
            "width": video.get("width"),
            "height": video.get("height"),
            "duration": (dur / 1000.0 if dur and dur > 1000 else dur) if dur else None,
            "size": size,
        }

    async def _stream(self, client, video_url, dest: Path, progress_cb, max_file_bytes, title) -> None:
        headers = {"User-Agent": _MOBILE_UA, "Referer": "https://www.douyin.com/"}
        async with client.stream("GET", video_url, headers=headers) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("content-length") or 0)
            if max_file_bytes and total > max_file_bytes:
                raise FileTooLargeError(total, max_file_bytes, title=title, is_estimate=True)
            done = 0
            with open(dest, "wb") as f:
                async for chunk in resp.aiter_bytes(65536):
                    f.write(chunk)
                    done += len(chunk)
                    if max_file_bytes and done > max_file_bytes:
                        f.close()
                        dest.unlink(missing_ok=True)
                        raise FileTooLargeError(done, max_file_bytes, title=title)
                    if progress_cb:
                        res = progress_cb({"downloaded_bytes": done, "total_bytes": total})
                        if hasattr(res, "__await__"):
                            await res
        if not done:
            dest.unlink(missing_ok=True)
            raise DownloadError("empty video response")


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
