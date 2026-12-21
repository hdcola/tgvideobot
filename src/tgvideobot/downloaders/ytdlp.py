from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Optional

from ..models import DownloadError, MediaItem, MediaResult, ProgressCallback

_THUMB_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


class YtDlpDownloader:
    name = "yt-dlp"

    def __init__(self, cookies_file: Optional[str] = None, name: Optional[str] = None):
        self.cookies_file = cookies_file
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
            "no_warnings": True,
            "writethumbnail": True,
            "progress_hooks": [hook],
        }
        if self.cookies_file:
            opts["cookiefile"] = self.cookies_file
        return opts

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
        self, url: str, out_dir: Path, progress_cb: Optional[ProgressCallback] = None
    ) -> MediaResult:
        loop = asyncio.get_running_loop()

        def hook(d: dict) -> None:
            if progress_cb is None:
                return
            res = progress_cb(d)
            if inspect.isawaitable(res):
                asyncio.run_coroutine_threadsafe(res, loop)

        try:
            return await asyncio.to_thread(self._run, url, out_dir, hook)
        except DownloadError:
            raise
        except Exception as e:
            raise DownloadError(f"yt-dlp failed: {e}") from e
