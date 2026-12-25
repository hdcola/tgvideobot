from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Literal, Optional, Union

ProgressCallback = Callable[[dict], Union[None, Awaitable[None]]]


class DownloadError(Exception):
    """Raised by a downloader when it cannot fetch the media."""


class NoFallbackDownloadError(DownloadError):
    """Definitive failure (e.g. private/deleted post): other adapters must not be tried and
    the message is already user-friendly, so it is shown as-is."""


def format_size(n: float) -> str:
    return f"{n / 1024 / 1024:.1f} MiB"


class FileTooLargeError(Exception):
    """Media exceeds the upload size limit (estimated before download or actual after)."""

    def __init__(
        self,
        actual_bytes: float,
        limit_bytes: float,
        title: Optional[str] = None,
        is_estimate: bool = False,
    ):
        self.actual_bytes = actual_bytes
        self.limit_bytes = limit_bytes
        self.title = title
        self.is_estimate = is_estimate
        limit = f"{limit_bytes / 1024 / 1024:g} MiB"
        if is_estimate:
            msg = f"视频预计大小 {format_size(actual_bytes)}，超过当前上限 {limit}，已跳过下载。"
        else:
            msg = f"视频实际大小 {format_size(actual_bytes)}，超过当前上限 {limit}，已清理临时文件并跳过上传。"
        super().__init__(msg)


@dataclass
class MediaItem:
    path: Path
    width: Optional[int] = None
    height: Optional[int] = None
    duration: Optional[float] = None
    thumbnail: Optional[Path] = None
    kind: Literal["video", "photo", "audio"] = "video"


@dataclass
class ContentBlock:
    """One ordered piece of an article body (text paragraph, heading, or inline photo)."""

    kind: Literal["paragraph", "heading", "photo", "table", "divider", "math"]
    text: Optional[str] = None
    photo_index: Optional[int] = None  # index into MediaResult.items for kind == "photo"
    rows: Optional[list[list[str]]] = None  # kind == "table": first row is the header


@dataclass
class MediaResult:
    items: list[MediaItem] = field(default_factory=list)
    title: Optional[str] = None
    source: str = ""  # name of the downloader adapter that produced it
    text: Optional[str] = None  # post body (e.g. tweet text), sent as a rich message
    author: Optional[str] = None  # display name of the author
    author_url: Optional[str] = None
    source_url: Optional[str] = None  # canonical link of the original post
    blocks: list[ContentBlock] = field(default_factory=list)  # ordered body (empty = no inline layout)

    @property
    def paths(self) -> list[Path]:
        return [i.path for i in self.items]
