from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

import httpx

from ..models import DownloadError, FileTooLargeError, MediaItem, MediaResult, ProgressCallback
from .ytdlp import YtDlpDownloader

log = logging.getLogger(__name__)

_XHS_HOSTS = ("xhslink.com", "xiaohongshu.com", "rednote.com")
# Mobile UA matters: with a desktop UA, overseas IPs get bounced to /login?redirectPath=...
# while the mobile UA gets the SSR note page (window.__INITIAL_STATE__) without cookies.
_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
)
_STATE_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>", re.S)
_UNDEF_RE = re.compile(r"(?<=[:,\[])\s*undefined\b")
_NOTE_ID_RE = re.compile(r"/(?:discovery/item|explore|item)/([0-9a-f]{16,32})", re.I)


def is_xhs_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in _XHS_HOSTS)


def unwrap_login_redirect(url: str) -> str:
    """`/login?redirectPath=<real url>` -> the real note URL (otherwise unchanged)."""
    p = urlparse(url)
    if p.path.rstrip("/") == "/login":
        rp = parse_qs(p.query).get("redirectPath")
        if rp and rp[0]:
            return rp[0]
    return url


def to_xiaohongshu_host(url: str) -> str:
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if host == "rednote.com" or host.endswith(".rednote.com"):
        return p._replace(netloc="www.xiaohongshu.com", scheme="https").geturl()
    return url


def _pick_stream(note: dict) -> dict:
    video = note.get("video") or {}
    stream = ((video.get("media") or {}).get("stream")) or {}
    cands = []
    for codec in ("h264", "h265", "av1", "h266"):  # h264 first: best Telegram compatibility
        for s in stream.get(codec) or []:
            if s.get("masterUrl"):
                cands.append((codec != "h264", -(s.get("height") or 0), -(s.get("size") or 0), s))
    if not cands:
        raise DownloadError("no video stream in note (image note or removed?)")
    cands.sort(key=lambda t: t[:3])
    return cands[0][3]


class XiaohongshuDownloader:
    """Xiaohongshu / RedNote adapter.

    Follows xhslink.com short links with a mobile UA, unwraps ``/login?redirectPath=``
    bounces, parses ``window.__INITIAL_STATE__`` for ``noteData.data.noteData.video``
    (no cookies needed) and streams the direct (watermark-free) h264 stream. Any
    parse/network failure is logged and falls back to yt-dlp. Captcha / login walls are
    never bypassed. FileTooLargeError is never swallowed.
    """

    name = "xiaohongshu"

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
        return is_xhs_url(url)

    async def download(
        self,
        url: str,
        out_dir: Path,
        progress_cb: Optional[ProgressCallback] = None,
        max_file_bytes: Optional[int] = None,
    ) -> MediaResult:
        try:
            return await self._native_fetch(url, out_dir, progress_cb, max_file_bytes)
        except FileTooLargeError:
            raise
        except Exception as e:  # noqa: BLE001 - any native failure -> yt-dlp fallback
            log.warning("xiaohongshu native parse failed (%s: %s); falling back to yt-dlp", type(e).__name__, e)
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
            last: Optional[Exception] = None
            for vurl in info["video_urls"]:
                try:
                    await self._stream(client, vurl, dest, progress_cb, max_file_bytes, title)
                    last = None
                    break
                except httpx.HTTPError as e:
                    dest.unlink(missing_ok=True)
                    last = e
            if last is not None:
                raise DownloadError(f"xiaohongshu video download failed: {last}") from last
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
                path=dest, width=info.get("width"), height=info.get("height"),
                duration=info.get("duration"), thumbnail=thumb,
            )
            return MediaResult(items=[item], title=title, source=self.name)
        finally:
            if own:
                await client.aclose()

    async def _get_state(self, client: httpx.AsyncClient, url: str) -> tuple[Optional[dict], str, str]:
        headers = {"User-Agent": _MOBILE_UA, "Referer": "https://www.xiaohongshu.com/"}
        try:
            r = await client.get(url, headers=headers)
        except httpx.HTTPError as e:
            raise DownloadError(f"xiaohongshu page request failed: {e}") from e
        final = str(r.url)
        unwrapped = unwrap_login_redirect(final)
        if unwrapped != final:
            log.info("xiaohongshu: unwrapped login redirect -> %s", unwrapped)
            return None, unwrapped, r.text
        m = _STATE_RE.search(r.text)
        if not m:
            return None, final, r.text
        try:
            return json.loads(_UNDEF_RE.sub("null", m.group(1))), final, r.text
        except ValueError as e:
            raise DownloadError(f"bad __INITIAL_STATE__: {e}") from e

    async def _resolve(self, client: httpx.AsyncClient, url: str) -> dict:
        url = unwrap_login_redirect(url)
        state, final, html = await self._get_state(client, url)
        tried = {url}
        # Login bounce (unwrapped) or SSR-less page: retry the real note URL, then its
        # xiaohongshu.com host variant.
        for nxt in (final, to_xiaohongshu_host(final)):
            if state is not None:
                break
            if nxt in tried:
                continue
            tried.add(nxt)
            state, final, html = await self._get_state(client, nxt)
        if state is None:
            hint = ""
            if "/login" in final:
                hint = " (login wall)"
            elif re.search(r"captcha|verify|滑块|验证", html[:5000], re.I):
                hint = " (captcha/verification page?)"
            raise DownloadError(f"no __INITIAL_STATE__ in page {final[:120]}{hint}")
        note = ((((state.get("noteData") or {}).get("data")) or {}).get("noteData")) or {}
        if not note:
            raise DownloadError("empty noteData in __INITIAL_STATE__")
        if note.get("type") != "video":
            raise DownloadError(f"note type {note.get('type')!r} is not a video")
        s = _pick_stream(note)
        urls = [s["masterUrl"], *(s.get("backupUrls") or [])]
        nid = str(note.get("noteId") or "")
        if not nid:
            m = _NOTE_ID_RE.search(final)
            nid = m.group(1) if m else "xhs"
        dur = s.get("duration") or s.get("videoDuration")
        cover = None
        for img in note.get("imageList") or []:
            cover = img.get("url") or next((i.get("url") for i in img.get("infoList") or []), None)
            if cover:
                break
        return {
            "id": nid,
            "title": note.get("title") or note.get("desc") or None,
            "video_urls": urls,
            "cover": cover,
            "width": s.get("width"),
            "height": s.get("height"),
            "duration": dur / 1000.0 if dur else None,
            "size": s.get("size"),
        }

    async def _stream(self, client, video_url, dest: Path, progress_cb, max_file_bytes, title) -> None:
        headers = {"User-Agent": _MOBILE_UA, "Referer": "https://www.xiaohongshu.com/"}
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
