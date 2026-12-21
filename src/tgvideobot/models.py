from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Optional, Union

ProgressCallback = Callable[[dict], Union[None, Awaitable[None]]]


class DownloadError(Exception):
    """Raised by a downloader when it cannot fetch the media."""


@dataclass
class MediaItem:
    path: Path
    width: Optional[int] = None
    height: Optional[int] = None
    duration: Optional[float] = None
    thumbnail: Optional[Path] = None


@dataclass
class MediaResult:
    items: list[MediaItem] = field(default_factory=list)
    title: Optional[str] = None
    source: str = ""  # name of the downloader adapter that produced it

    @property
    def paths(self) -> list[Path]:
        return [i.path for i in self.items]
