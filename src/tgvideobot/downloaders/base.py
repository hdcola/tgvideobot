from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional, Protocol, runtime_checkable

from ..models import DownloadError, FileTooLargeError, NoFallbackDownloadError, MediaResult, ProgressCallback

log = logging.getLogger(__name__)


@runtime_checkable
class Downloader(Protocol):
    name: str

    def can_handle(self, url: str) -> bool: ...

    async def download(
        self,
        url: str,
        out_dir: Path,
        progress_cb: Optional[ProgressCallback] = None,
        max_file_bytes: Optional[int] = None,
    ) -> MediaResult: ...


class DownloaderRegistry:
    """Ordered list of adapters; tries every matching one until one succeeds."""

    def __init__(self, downloaders: list[Downloader] | None = None):
        self._downloaders: list[Downloader] = list(downloaders or [])

    def register(self, d: Downloader) -> None:
        self._downloaders.append(d)

    def candidates(self, url: str) -> list[Downloader]:
        return [d for d in self._downloaders if d.can_handle(url)]

    async def download(
        self,
        url: str,
        out_dir: Path,
        progress_cb: Optional[ProgressCallback] = None,
        max_file_bytes: Optional[int] = None,
    ) -> MediaResult:
        cands = self.candidates(url)
        if not cands:
            raise DownloadError(f"No downloader can handle URL: {url}")
        errors: list[str] = []
        for d in cands:
            try:
                if max_file_bytes is None:
                    return await d.download(url, out_dir, progress_cb)
                return await d.download(url, out_dir, progress_cb, max_file_bytes=max_file_bytes)
            except FileTooLargeError:
                raise  # same video would be too large for every adapter
            except NoFallbackDownloadError:
                raise  # definitive, user-friendly failure: no fallback, no prefix
            except Exception as e:  # fall back to next adapter
                log.warning("Downloader %s failed for %s: %s", d.name, url, e)
                errors.append(f"{d.name}: {e}")
        raise DownloadError("All downloaders failed: " + "; ".join(errors))
