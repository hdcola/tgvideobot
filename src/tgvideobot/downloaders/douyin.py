from __future__ import annotations

import asyncio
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
