from __future__ import annotations

import json
import asyncio
import logging
import re
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

import httpx

from ..models import DownloadError, FileTooLargeError, MediaItem, MediaResult, ProgressCallback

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
_TIMEOUT = httpx.Timeout(connect=15.0, read=30.0, write=30.0, pool=15.0)
_ATTEMPTS = 3
_BACKOFF = 1.0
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


def _image_urls(note: dict) -> list[str]:
    """Best watermark-free URL per image: infoList H5_DTL -> url -> urlDefault -> urlPre."""
    out: list[str] = []
    for img in note.get("imageList") or []:
        if not isinstance(img, dict):
            continue
        u = next((i.get("url") for i in img.get("infoList") or []
                  if isinstance(i, dict) and i.get("imageScene") == "H5_DTL" and i.get("url")), None)
        u = u or img.get("url") or img.get("urlDefault") or img.get("urlPre")
        if u and u not in out:
            out.append(u)
    return out


def _image_ext(url: str, content_type: Optional[str]) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    by_ct = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
             "image/heic": ".heic", "image/avif": ".avif"}
    if ct in by_ct:
        return by_ct[ct]
    suf = Path(urlparse(url).path).suffix.lower()
    return suf if suf in (".jpg", ".jpeg", ".png", ".webp", ".gif") else ".jpg"


class XiaohongshuDownloader:
    """Xiaohongshu / RedNote adapter.

    Follows xhslink.com short links with a mobile UA, unwraps ``/login?redirectPath=``
    bounces, parses ``window.__INITIAL_STATE__`` for ``noteData.data.noteData.video``
    (no cookies needed) and streams the direct (watermark-free) h264 stream. Any
    parse/network failure raises DownloadError (with the exception class name) so the registry
    falls back to the generic yt-dlp adapter exactly once; no inner yt-dlp run. Transient
    httpx timeout/transport errors are retried a few times. Captcha / login walls are
    never bypassed. FileTooLargeError is never swallowed.
    """

    name = "xiaohongshu"

    def __init__(
        self,
        cookies_file: Optional[str] = None,
        client: Optional[httpx.AsyncClient] = None,
        timeout: Optional[httpx.Timeout | float] = None,
        attempts: int = _ATTEMPTS,
        backoff: float = _BACKOFF,
        **_ignored,  # cookies/yt-dlp kwargs kept for registry compatibility
    ):
        self._client = client
        self._timeout = timeout if timeout is not None else _TIMEOUT
        self._attempts = max(1, attempts)
        self._backoff = backoff

    async def _retry(self, what: str, fn):
        """Run ``fn`` retrying transient httpx timeout/transport errors with short backoff."""
        for i in range(1, self._attempts + 1):
            try:
                return await fn()
            except (httpx.TimeoutException, httpx.TransportError) as e:
                if i >= self._attempts:
                    raise
                log.info("xiaohongshu %s transient %s: %s (attempt %d/%d)", what,
                         type(e).__name__, e, i, self._attempts)
                await asyncio.sleep(self._backoff * i)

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
        except (FileTooLargeError, DownloadError):
            raise
        except Exception as e:  # noqa: BLE001 - registry falls back to yt-dlp
            raise DownloadError(f"xiaohongshu native fetch failed: {type(e).__name__}: {e}") from e

    async def _native_fetch(self, url, out_dir: Path, progress_cb, max_file_bytes) -> MediaResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        own = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._timeout, follow_redirects=True)
        try:
            info = await self._resolve(client, url)
            if info.get("kind") == "images":
                return await self._download_images(client, info, url, out_dir, max_file_bytes)
            title = info["title"]
            est = info.get("size")
            if max_file_bytes and est and est > max_file_bytes:
                raise FileTooLargeError(est, max_file_bytes, title=title, is_estimate=True)
            safe = re.sub(r"[^\w.-]+", "_", info["id"])[:64]
            dest = out_dir / f"{safe}.mp4"
            last: Optional[Exception] = None
            for vurl in info["video_urls"]:
                try:
                    await self._retry("video stream", lambda: self._stream(
                        client, vurl, dest, progress_cb, max_file_bytes, title))
                    last = None
                    break
                except httpx.HTTPError as e:
                    dest.unlink(missing_ok=True)
                    last = e
            if last is not None:
                raise DownloadError(
                    f"xiaohongshu video download failed: {type(last).__name__}: {last}") from last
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

    async def _download_images(self, client, info: dict, url: str, out_dir: Path,
                               max_file_bytes) -> MediaResult:
        safe = re.sub(r"[^\w.-]+", "_", info["id"])[:64]
        headers = {"User-Agent": _MOBILE_UA, "Referer": "https://www.xiaohongshu.com/"}
        items: list[MediaItem] = []
        for idx, iurl in enumerate(info["image_urls"], 1):
            try:
                r = await self._retry("image", lambda: client.get(iurl, headers=headers))
                r.raise_for_status()
                data = r.content
                if not data:
                    raise DownloadError("empty image response")
                if max_file_bytes and len(data) > max_file_bytes:
                    log.warning("xiaohongshu image %d too large (%d bytes), skipped", idx, len(data))
                    continue
                dest = out_dir / f"{safe}_{idx}{_image_ext(iurl, r.headers.get('content-type'))}"
                dest.write_bytes(data)
                items.append(MediaItem(path=dest, kind="photo"))
            except (httpx.HTTPError, DownloadError) as e:
                log.warning("xiaohongshu image %d/%d failed: %s: %s", idx,
                            len(info["image_urls"]), type(e).__name__, e)
        if not items:
            raise DownloadError("xiaohongshu image note: all images failed to download")
        return MediaResult(
            items=items, title=info["title"], author=info["author"], text=info["text"],
            source_url=url, source=self.name,
        )

    async def _get_state(self, client: httpx.AsyncClient, url: str) -> tuple[Optional[dict], str, str]:
        headers = {"User-Agent": _MOBILE_UA, "Referer": "https://www.xiaohongshu.com/"}
        try:
            r = await self._retry("page request", lambda: client.get(url, headers=headers))
        except httpx.HTTPError as e:
            raise DownloadError(f"xiaohongshu page request failed: {type(e).__name__}: {e}") from e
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
        is_video = note.get("type") == "video" or bool(note.get("video"))
        image_urls = _image_urls(note)
        if not is_video or (note.get("type") == "normal" and image_urls):
            if not image_urls:
                raise DownloadError(
                    f"note type {note.get('type')!r} has neither video nor images")
            user = note.get("user") or {}
            nid = str(note.get("noteId") or "")
            if not nid:
                m = _NOTE_ID_RE.search(final)
                nid = m.group(1) if m else "xhs"
            return {
                "kind": "images",
                "id": nid,
                "title": note.get("title") or None,
                "author": user.get("nickName") or user.get("nickname") or None,
                "text": (note.get("desc") or "").strip() or None,
                "image_urls": image_urls,
            }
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
