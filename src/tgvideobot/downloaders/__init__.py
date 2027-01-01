from __future__ import annotations

from ..config import Settings
from .apple_music import AppleMusicDownloader
from .apple_podcasts import ApplePodcastsDownloader
from .base import Downloader, DownloaderRegistry
from .douyin import DouyinApiDownloader, DouyinLocalDownloader
from .fxtwitter import FxTwitterDownloader
from .instagram import InstagramDownloader
from .threads import ThreadsDownloader
from .wechat import WechatArticleDownloader
from .xiaohongshu import XiaohongshuDownloader
from .ytdlp import YtDlpDownloader

__all__ = [
    "AppleMusicDownloader",
    "ApplePodcastsDownloader",
    "Downloader",
    "DownloaderRegistry",
    "DouyinApiDownloader",
    "DouyinLocalDownloader",
    "FxTwitterDownloader",
    "InstagramDownloader",
    "ThreadsDownloader",
    "WechatArticleDownloader",
    "XiaohongshuDownloader",
    "YtDlpDownloader",
    "build_registry",
]


def build_registry(s: Settings) -> DownloaderRegistry:
    """Order = priority. Douyin-specific adapters first, generic yt-dlp last as fallback."""
    reg = DownloaderRegistry()
    if s.DOUYIN_BACKEND == "api" and s.DOUYIN_API_URL:
        reg.register(DouyinApiDownloader(s.DOUYIN_API_URL, api_key=s.DOUYIN_API_KEY))
    kw = dict(
        js_runtimes=s.YTDLP_JS_RUNTIMES,
        retries=s.YTDLP_RETRIES,
        fragment_retries=s.YTDLP_FRAGMENT_RETRIES,
    )
    reg.register(DouyinLocalDownloader(s.YTDLP_COOKIES_FILE, **kw))
    reg.register(XiaohongshuDownloader(s.YTDLP_COOKIES_FILE, **kw))
    reg.register(WechatArticleDownloader())
    reg.register(ThreadsDownloader())
    reg.register(ApplePodcastsDownloader())
    reg.register(
        AppleMusicDownloader(
            youtube_fallback=s.APPLE_MUSIC_YOUTUBE_FALLBACK,
            cookies_file=s.YTDLP_COOKIES_FILE,
            **kw,
        )
    )
    # X/Twitter: fxtwitter first (full Note Tweet text; yt-dlp truncates title to 81 chars),
    # falls back to yt-dlp on failure
    reg.register(FxTwitterDownloader())
    # Instagram /p/ image posts (yt-dlp can't do photos); video posts fall back to yt-dlp
    reg.register(InstagramDownloader())
    reg.register(YtDlpDownloader(s.YTDLP_COOKIES_FILE, **kw))
    return reg
