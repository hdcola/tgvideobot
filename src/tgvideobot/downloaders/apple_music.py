from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from ..models import (
    DownloadError,
    FileTooLargeError,
    MediaItem,
    MediaResult,
    NoFallbackDownloadError,
    ProgressCallback,
)
from .apple_podcasts import _COUNTRY_RE, _LOOKUP_URL, _UA, ApplePodcastsDownloader
from .ytdlp import YtDlpDownloader

log = logging.getLogger(__name__)

_HOST = "music.apple.com"
_NEED_TRACK_MSG = "请发送 Apple Music 的具体单曲链接（含 ?i= 或 /song/）。"
_NOT_FOUND_MSG = "未找到该 Apple Music 单曲信息。"
_SONG_RE = re.compile(r"/song/[^/]*/(\d+)|/song/(\d+)")
_PREVIEW_NOTE = "30 秒官方试听片段，完整版请点下方原帖。"
_NO_PREVIEW_NOTE = "该曲目暂无官方试听片段，完整版请点下方原帖。"
_YT_NOTE = "音频来源：YouTube 公开搜索匹配（{url}）"
_YT_SEARCH_N = 5
_YT_MAX_DIFF = 60  # seconds vs official duration
_YT_MAX_UNKNOWN = 600  # seconds cap when official duration unknown
_BAD_KEYWORDS = (
    "live", "cover", "翻唱", "karaoke", "卡拉ok", "伴奏", "instrumental",
    "reaction", "remix", "sped up", "slowed", "nightcore", "现场", "演唱会",
)


def score_candidate(cand: dict, track_name: str, target_duration: Optional[int]) -> Optional[float]:
    """Lower is better; None = reject. Closest duration wins, non-original keywords are penalised."""
    dur = cand.get("duration")
    if not isinstance(dur, (int, float)) or dur <= 0:
        return None
    if target_duration:
        diff = abs(dur - target_duration)
        if diff > _YT_MAX_DIFF:
            return None
    else:
        diff = 0
        if dur > _YT_MAX_UNKNOWN or dur < 30:
            return None
    title = (cand.get("title") or "").lower()
    ref = (track_name or "").lower()
    score = float(diff)
    for kw in _BAD_KEYWORDS:
        if kw in title and kw not in ref:
            score += 40
    if ref and ref.strip(" -") not in title:
        score += 15
    return score


def pick_candidate(cands: list, track_name: str, target_duration: Optional[int]) -> Optional[dict]:
    best, best_score = None, None
    for c in cands:
        if not c:
            continue
        sc = score_candidate(c, track_name, target_duration)
        if sc is not None and (best_score is None or sc < best_score):
            best, best_score = c, sc
    return best


def _host_ok(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host == _HOST or host.endswith("." + _HOST)


def parse_music_url(url: str) -> tuple[Optional[str], Optional[str]]:
    """(country, track_id) from an Apple Music URL; track_id None for album-only links."""
    p = urlparse(url)
    c = _COUNTRY_RE.match(p.path)
    q = parse_qs(p.query).get("i", [None])[0]
    track = q if q and q.isdigit() else None
    if not track:
        m = _SONG_RE.search(unquote(p.path))
        if m:
            track = m.group(1) or m.group(2)
    return (c.group(1).lower() if c else None, track)


def _fmt_duration(ms) -> Optional[str]:
    if not isinstance(ms, (int, float)) or not ms:
        return None
    s = int(ms) // 1000
    return f"{s // 60}:{s % 60:02d}"


class AppleMusicDownloader(ApplePodcastsDownloader):
    name = "apple-music"

    def __init__(
        self,
        client: Optional[httpx.AsyncClient] = None,
        youtube_fallback: bool = True,
        cookies_file: Optional[str] = None,
        js_runtimes: Optional[str] = None,
        retries: int = 3,
        fragment_retries: int = 5,
    ):
        super().__init__(client)
        self.youtube_fallback = youtube_fallback
        self._yt = YtDlpDownloader(
            cookies_file, js_runtimes=js_runtimes, retries=retries, fragment_retries=fragment_retries,
        ) if youtube_fallback else None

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
            raise DownloadError(f"not an Apple Music URL: {url}")
        country, track_id = parse_music_url(url)
        if not track_id:
            raise NoFallbackDownloadError(_NEED_TRACK_MSG)
        out_dir.mkdir(parents=True, exist_ok=True)
        own = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._timeout, follow_redirects=True)
        try:
            info = await self._lookup_track(client, track_id, country)
            return await self._build_music(client, info, url, track_id, out_dir, max_file_bytes)
        finally:
            if own:
                await client.aclose()

    async def _lookup_track_once(self, client, track_id: str, country: Optional[str]) -> Optional[dict]:
        params = {"id": track_id}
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
            if r.get("trackName") and (r.get("wrapperType") in (None, "track") or r.get("kind") == "song"):
                return r
        return None

    async def _lookup_track(self, client, track_id: str, country: Optional[str]) -> dict:
        info = await self._lookup_track_once(client, track_id, country)
        if info is None and country:
            info = await self._lookup_track_once(client, track_id, None)
        if info is None:
            raise NoFallbackDownloadError(_NOT_FOUND_MSG)
        return info

    async def _build_music(self, client, info: dict, url: str, track_id: str, out_dir: Path, max_file_bytes) -> MediaResult:
        title = info.get("trackName")
        thumb: Optional[Path] = None
        art = info.get("artworkUrl100")
        if art:
            art = art.replace("100x100bb", "600x600bb")
            try:
                thumb = await self._download_thumb(client, art, out_dir / f"apple_music_{track_id}_cover.jpg")
            except Exception as e:
                log.warning("apple music artwork failed %s: %s", art, e)
                thumb = None

        parts = []
        if info.get("collectionName"):
            parts.append(f"专辑：{info['collectionName']}")
        if info.get("primaryGenreName"):
            parts.append(f"流派：{info['primaryGenreName']}")
        dur = _fmt_duration(info.get("trackTimeMillis"))
        if dur:
            parts.append(f"完整时长：{dur}")
        meta = " · ".join(parts)

        yt = None
        if self.youtube_fallback:
            try:
                yt = await self._try_youtube(info, out_dir, track_id, max_file_bytes)
            except Exception as e:
                log.warning("apple music youtube match failed, falling back to preview: %s", e)
        preview = info.get("previewUrl")
        if yt:
            dest, yt_url, yt_dur = yt
            item = MediaItem(path=dest, duration=yt_dur, thumbnail=thumb, kind="audio")
            if dur:
                meta = meta.replace("完整时长：", "时长：")
            note = _YT_NOTE.format(url=yt_url)
        elif preview:
            dest = await self._download_preview(client, preview, out_dir, track_id, max_file_bytes, title)
            item = MediaItem(path=dest, duration=30, thumbnail=thumb, kind="audio")
            note = _PREVIEW_NOTE
        elif thumb:
            item = MediaItem(path=thumb, kind="photo")
            note = _NO_PREVIEW_NOTE
        else:
            raise NoFallbackDownloadError(_NOT_FOUND_MSG)
        text = f"{meta}\n{note}" if meta else note
        return MediaResult(
            title=title,
            author=info.get("artistName"),
            text=text,
            source_url=url,
            source=self.name,
            items=[item],
        )

    def _yt_opts(self, out_dir: Path) -> dict:
        opts = self._yt._build_opts(out_dir, lambda d: None)
        opts.pop("writethumbnail", None)
        opts.pop("progress_hooks", None)
        opts.pop("merge_output_format", None)
        opts["format"] = "bestaudio[ext=m4a]/bestaudio/best"
        opts["outtmpl"] = str(out_dir / "%(id)s.%(ext)s")
        return opts

    def _yt_search(self, query: str, out_dir: Path) -> list:
        import yt_dlp

        with yt_dlp.YoutubeDL(self._yt_opts(out_dir)) as ydl:
            info = ydl.extract_info(f"ytsearch{_YT_SEARCH_N}:{query}", download=False)
        return [e for e in ((info or {}).get("entries") or []) if e]

    def _yt_download(self, url: str, out_dir: Path, track_id: str) -> Path:
        import yt_dlp

        opts = self._yt_opts(out_dir)
        opts["outtmpl"] = str(out_dir / f"apple_music_{track_id}_yt.%(ext)s")
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}]
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(url, download=True)
        dest = out_dir / f"apple_music_{track_id}_yt.m4a"
        if not dest.exists():
            raise DownloadError("yt-dlp produced no audio file")
        return dest

    async def _try_youtube(self, info: dict, out_dir: Path, track_id: str, max_file_bytes):
        """(path, youtube_url, duration) or None -> caller falls back to the official preview."""
        title, artist = info.get("trackName") or "", info.get("artistName") or ""
        ms = info.get("trackTimeMillis")
        target = int(ms) // 1000 if isinstance(ms, (int, float)) and ms else None
        cands = await asyncio.to_thread(self._yt_search, f"{artist} {title}".strip(), out_dir)
        pool = list(cands)
        while pool:
            best = pick_candidate(pool, title, target)
            if not best:
                break
            pool.remove(best)
            size = best.get("filesize") or best.get("filesize_approx")
            if max_file_bytes and size and size > max_file_bytes:
                log.warning("apple music youtube candidate too large (%s > %s): %s", size, max_file_bytes, best.get("webpage_url"))
                continue
            url = best.get("webpage_url") or best.get("original_url") or (
                f"https://www.youtube.com/watch?v={best['id']}" if best.get("id") else None)
            if not url:
                continue
            log.info("apple music youtube match: %s (%ss) %s", best.get("title"), best.get("duration"), url)
            dest = await asyncio.to_thread(self._yt_download, url, out_dir, track_id)
            if max_file_bytes and dest.stat().st_size > max_file_bytes:
                log.warning("apple music youtube audio exceeds max size, falling back: %s", url)
                dest.unlink(missing_ok=True)
                return None
            return dest, url, int(best.get("duration") or 0) or None
        log.warning("apple music: no suitable YouTube candidate for %s - %s", artist, title)
        return None

    async def _download_preview(self, client, audio_url: str, out_dir: Path, track_id: str, max_file_bytes, title) -> Path:
        # Apple serves previews as audio/x-m4p; always store as .m4a.
        if max_file_bytes:
            try:
                head = await client.head(audio_url, headers={"User-Agent": _UA}, timeout=self._timeout, follow_redirects=True)
                total = int(head.headers.get("content-length") or 0) if head.status_code == 200 else 0
            except (httpx.HTTPError, ValueError):
                total = 0
            if total > max_file_bytes:
                raise FileTooLargeError(total, max_file_bytes, title=title, is_estimate=True)

        dest = out_dir / f"apple_music_{track_id}.m4a"

        async def once() -> None:
            async with client.stream(
                "GET", audio_url, headers={"User-Agent": _UA}, timeout=self._timeout, follow_redirects=True,
            ) as resp:
                if resp.status_code != 200:
                    raise DownloadError(f"audio HTTP {resp.status_code}")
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

        await self._retry("audio download", once)
        return dest
