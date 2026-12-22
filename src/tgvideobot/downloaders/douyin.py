from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx

from ..models import DownloadError, FileTooLargeError, MediaItem, MediaResult, ProgressCallback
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


_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
_DEFAULT_REFERER = "https://www.douyin.com/"


class DouyinApiDownloader:
    """Plan-3 adapter for the Douyin_TikTok_Download_API (v5, "dtk") sidecar.

    Sidecar contract (https://github.com/Evil0ctal/Douyin_TikTok_Download_API, v5):

      POST {api_url}/api/v1/parse?wait=N      header ``X-API-Key: <key with douyin:read>``
           body {"url": "<share url>"}
      -> 200 envelope, or 202 {"task_id", "state"} when not finished within ``wait``
         (then poll GET /api/v1/tasks/{task_id} until state is done|failed;
          the content is at body.data.data).
      envelope: {"success": bool, "data": <Content>, "error": {"code","message"}|null, "meta": {...}}
      Content: {"content_id", "title", "duration_ms", "kind": "video"|"image_album",
                "media": {"video": {"url", "urls": [mirrors], "width", "height",
                                    "size_bytes", "watermark": false},
                          "streams": [...], "covers": [{"url", ...}],
                          "access": {"referer": "https://www.douyin.com/"}}}

    The CDN links are signed and check ``Referer``/``User-Agent``; they are sent on the
    media request, and each candidate URL (url + urls mirrors) is tried in order.
    """

    name = "douyin-api"

    def __init__(
        self,
        api_url: Optional[str],
        api_key: Optional[str] = None,
        enabled: bool = True,
        client: Optional[httpx.AsyncClient] = None,
        timeout: float = 30.0,
        wait_seconds: int = 25,
        task_timeout: float = 90.0,
        poll_interval: float = 1.0,
    ):
        self.api_url = (api_url or "").rstrip("/")
        self.api_key = api_key or None
        self.enabled = enabled
        self._client = client
        self._timeout = timeout
        self._wait = wait_seconds
        self._task_timeout = task_timeout
        self._poll = poll_interval

    def can_handle(self, url: str) -> bool:
        return self.enabled and bool(self.api_url) and is_douyin_url(url)

    # -- sidecar API ---------------------------------------------------------
    def _api_headers(self) -> dict:
        return {"X-API-Key": self.api_key} if self.api_key else {}

    @staticmethod
    def _unwrap(body: dict) -> dict:
        if not isinstance(body, dict) or not body.get("success"):
            err = (body or {}).get("error") if isinstance(body, dict) else None
            err = err or {}
            raise DownloadError(
                f"douyin api error: {err.get('code', 'UNKNOWN')}: {err.get('message', '')}"
            )
        return body.get("data") or {}

    async def _parse(self, client: httpx.AsyncClient, url: str) -> dict:
        try:
            r = await client.post(
                f"{self.api_url}/api/v1/parse",
                params={"wait": self._wait},
                json={"url": url},
                headers=self._api_headers(),
                timeout=self._wait + self._timeout,
            )
            if r.status_code not in (200, 202):
                try:
                    self._unwrap(r.json())
                except ValueError:
                    pass
                r.raise_for_status()
            body = r.json()
            if r.status_code == 200:
                return self._unwrap(body)
            task_id = self._unwrap(body).get("task_id")
            if not task_id:
                raise DownloadError("douyin api returned 202 without task_id")
            return await self._poll_task(client, task_id)
        except (httpx.HTTPError, ValueError) as e:
            raise DownloadError(f"douyin api request failed: {e}") from e

    async def _poll_task(self, client: httpx.AsyncClient, task_id: str) -> dict:
        deadline = asyncio.get_running_loop().time() + self._task_timeout
        while True:
            r = await client.get(
                f"{self.api_url}/api/v1/tasks/{task_id}", headers=self._api_headers()
            )
            r.raise_for_status()
            task = self._unwrap(r.json())
            state = task.get("state")
            if state == "done":
                return task.get("data") or {}
            if state == "failed":
                err = task.get("error") or {}
                raise DownloadError(
                    f"douyin api task failed: {err.get('code', 'UNKNOWN')}: {err.get('message', '')}"
                )
            if asyncio.get_running_loop().time() >= deadline:
                raise DownloadError("douyin api task timed out")
            await asyncio.sleep(self._poll)

    @staticmethod
    def _pick_video(media: dict) -> Optional[dict]:
        """Prefer a watermark-free stream: media.video first, then media.streams."""
        cands = [media.get("video")] + list(media.get("streams") or [])
        cands = [c for c in cands if isinstance(c, dict) and (c.get("url") or c.get("urls"))]
        clean = [c for c in cands if not c.get("watermark")]
        return (clean or cands or [None])[0]

    # -- download ------------------------------------------------------------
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
            data = await self._parse(client, url)
            media = data.get("media") or {}
            video = self._pick_video(media)
            if not video:
                raise DownloadError("douyin api returned no video stream")
            urls: list[str] = []
            for u in [video.get("url"), *(video.get("urls") or [])]:
                if u and u not in urls:
                    urls.append(u)
            title = data.get("title") or None

            size_hint = video.get("size_bytes")
            if max_file_bytes and size_hint and size_hint > max_file_bytes:
                raise FileTooLargeError(size_hint, max_file_bytes, title=title, is_estimate=True)

            access = media.get("access") or {}
            headers = {"User-Agent": _UA, "Referer": access.get("referer") or _DEFAULT_REFERER}
            safe = re.sub(r"[^\w.-]+", "_", str(data.get("content_id") or "douyin"))[:64]
            dest = out_dir / f"{safe}.mp4"
            last_err: Optional[Exception] = None
            for cand in urls:
                try:
                    await self._stream_to(client, cand, headers, dest, progress_cb, max_file_bytes, title)
                    last_err = None
                    break
                except httpx.HTTPError as e:
                    dest.unlink(missing_ok=True)
                    last_err = e
            if last_err is not None:
                raise DownloadError(f"douyin video download failed: {last_err}") from last_err

            thumb = None
            covers = media.get("covers") or []
            if covers and covers[0].get("url"):
                try:
                    cr = await client.get(covers[0]["url"], headers=headers)
                    cr.raise_for_status()
                    thumb = out_dir / f"{safe}.jpg"
                    thumb.write_bytes(cr.content)
                except httpx.HTTPError:
                    thumb = None
            dur = data.get("duration_ms")
            item = MediaItem(
                path=dest,
                width=video.get("width"),
                height=video.get("height"),
                duration=(dur / 1000.0) if dur else None,
                thumbnail=thumb,
            )
            return MediaResult(items=[item], title=title, source=self.name)
        finally:
            if own:
                await client.aclose()

    @staticmethod
    async def _stream_to(client, url, headers, dest, progress_cb, max_file_bytes, title):
        async with client.stream("GET", url, headers=headers) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("content-length") or 0)
            if max_file_bytes and total > max_file_bytes:
                raise FileTooLargeError(total, max_file_bytes, title=title, is_estimate=True)
            done = 0
            try:
                with open(dest, "wb") as f:
                    async for chunk in resp.aiter_bytes(65536):
                        f.write(chunk)
                        done += len(chunk)
                        if max_file_bytes and done > max_file_bytes:
                            raise FileTooLargeError(done, max_file_bytes, title=title)
                        if progress_cb:
                            res = progress_cb({"downloaded_bytes": done, "total_bytes": total})
                            if hasattr(res, "__await__"):
                                await res
            except FileTooLargeError:
                dest.unlink(missing_ok=True)
                raise
