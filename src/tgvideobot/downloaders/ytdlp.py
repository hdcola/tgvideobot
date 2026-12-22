from __future__ import annotations

import asyncio
import inspect
import logging
import shutil
from pathlib import Path
from typing import Optional

from ..models import DownloadError, FileTooLargeError, MediaItem, MediaResult, ProgressCallback

logger = logging.getLogger(__name__)

_THUMB_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


class YtDlpLogger:
    """Forward yt-dlp messages to Python logging so warnings are not swallowed."""

    def debug(self, msg: str) -> None:
        # yt-dlp routes both debug and plain info output here ("[debug] " prefix for debug).
        if msg.startswith("[debug] "):
            logger.debug("yt-dlp: %s", msg)
        else:
            logger.info("yt-dlp: %s", msg)

    def info(self, msg: str) -> None:
        logger.info("yt-dlp: %s", msg)

    def warning(self, msg: str) -> None:
        logger.warning("yt-dlp: %s", msg)

    def error(self, msg: str) -> None:
        logger.error("yt-dlp: %s", msg)


def build_js_runtimes(spec: Optional[str]) -> dict:
    """Build yt-dlp `js_runtimes` dict ({name: {"path": ...}}).

    spec: comma separated `name` or `name:/path`; empty -> auto-detect deno/node via PATH.
    """
    runtimes: dict[str, dict] = {}
    if spec and spec.strip():
        for part in spec.replace(";", ",").split(","):
            part = part.strip()
            if not part:
                continue
            name, _, path = part.partition(":")
            name = name.strip().lower()
            path = path.strip()
            if not path:
                path = shutil.which(name) or ""
            runtimes[name] = {"path": path} if path else {}
        return runtimes
    for name in ("deno", "node"):
        path = shutil.which(name)
        if path:
            runtimes[name] = {"path": path}
    return runtimes


class YtDlpDownloader:
    name = "yt-dlp"

    def __init__(
        self,
        cookies_file: Optional[str] = None,
        name: Optional[str] = None,
        js_runtimes: Optional[str] = None,
        retries: int = 3,
        fragment_retries: int = 5,
    ):
        self.cookies_file = cookies_file
        self.js_runtimes = build_js_runtimes(js_runtimes)
        self.retries = retries
        self.fragment_retries = fragment_retries
        if not self.js_runtimes:
            logger.warning(
                "No JS runtime (deno/node) found; YouTube downloads may fail with 403. "
                "Install deno or node, or set YTDLP_JS_RUNTIMES."
            )
        if name:
            self.name = name

    def can_handle(self, url: str) -> bool:
        return url.lower().startswith(("http://", "https://"))

    def _build_opts(self, out_dir: Path, hook) -> dict:
        opts = {
            "outtmpl": str(out_dir / "%(id)s.%(ext)s"),
            "format": "bv*+ba/b",
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": False,
            "logger": YtDlpLogger(),
            "retries": self.retries,
            "fragment_retries": self.fragment_retries,
            "extractor_retries": self.retries,
            "socket_timeout": 30,
            "writethumbnail": True,
            "progress_hooks": [hook],
        }
        if self.js_runtimes:
            opts["js_runtimes"] = self.js_runtimes
        if self.cookies_file:
            opts["cookiefile"] = self.cookies_file
        return opts

    @staticmethod
    def _estimate_size(info: dict) -> Optional[float]:
        """Best-effort total bytes from extract_info(download=False); None if unknown."""
        entries = info.get("entries")
        if entries:
            sizes = [YtDlpDownloader._estimate_size(e) for e in entries if e]
            return None if not sizes or any(s is None for s in sizes) else sum(sizes)
        for key in ("filesize", "filesize_approx"):
            if info.get(key):
                return info[key]
        fmts = info.get("requested_formats")
        if fmts:
            sizes = [f.get("filesize") or f.get("filesize_approx") for f in fmts]
            if all(sizes):
                return sum(sizes)
        return None

    def _precheck(self, url: str, out_dir: Path, hook, max_file_bytes: int) -> None:
        import yt_dlp

        with yt_dlp.YoutubeDL(self._build_opts(out_dir, hook)) as ydl:
            info = ydl.extract_info(url, download=False)
        if not info:
            return
        est = self._estimate_size(info)
        if est is not None and est > max_file_bytes:
            raise FileTooLargeError(est, max_file_bytes, title=info.get("title"), is_estimate=True)

    def _run(self, url: str, out_dir: Path, hook) -> MediaResult:
        import yt_dlp

        out_dir.mkdir(parents=True, exist_ok=True)
        with yt_dlp.YoutubeDL(self._build_opts(out_dir, hook)) as ydl:
            info = ydl.extract_info(url, download=True)
        if info is None:
            raise DownloadError("yt-dlp returned no info")
        entries = info.get("entries") or [info]
        files = sorted(p for p in out_dir.iterdir() if p.is_file())
        thumbs = {p.stem: p for p in files if p.suffix.lower() in _THUMB_EXTS}
        items: list[MediaItem] = []
        for p in files:
            if p.suffix.lower() in _THUMB_EXTS or p.suffix in (".part", ".json"):
                continue
            meta = next((e for e in entries if e and e.get("id") == p.stem), info)
            items.append(
                MediaItem(
                    path=p,
                    width=meta.get("width"),
                    height=meta.get("height"),
                    duration=meta.get("duration"),
                    thumbnail=thumbs.get(p.stem),
                )
            )
        if not items:
            raise DownloadError("yt-dlp produced no media files")
        return MediaResult(items=items, title=info.get("title"), source=self.name)

    async def download(
        self,
        url: str,
        out_dir: Path,
        progress_cb: Optional[ProgressCallback] = None,
        max_file_bytes: Optional[int] = None,
    ) -> MediaResult:
        loop = asyncio.get_running_loop()

        def hook(d: dict) -> None:
            if progress_cb is None:
                return
            res = progress_cb(d)
            if inspect.isawaitable(res):
                asyncio.run_coroutine_threadsafe(res, loop)

        try:
            if max_file_bytes:
                await asyncio.to_thread(self._precheck, url, out_dir, hook, max_file_bytes)
            return await asyncio.to_thread(self._run, url, out_dir, hook)
        except (DownloadError, FileTooLargeError):
            raise
        except Exception as e:
            raise DownloadError(f"yt-dlp failed: {e}") from e
