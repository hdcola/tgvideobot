from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import urlparse

_URL_RE = re.compile(r"https?://[^\s<>\"'\u3000-\u303f\uff00-\uffef\u4e00-\u9fff]+", re.IGNORECASE)
_TRAIL = ".,;:!?)]}>*~\u3002\uff0c\uff01\uff1f"


def extract_urls(text: str) -> list[str]:
    """Extract clean, de-duplicated http(s) URLs from messy share text."""
    out: list[str] = []
    for m in _URL_RE.findall(text or ""):
        u = m.rstrip(_TRAIL)
        if u and u not in out:
            out.append(u)
    return out


SUPPORTED_DOMAINS: tuple[str, ...] = (
    # YouTube
    "youtube.com", "youtu.be", "m.youtube.com",
    # Douyin
    "douyin.com", "v.douyin.com", "iesdouyin.com",
    # X / Twitter
    "x.com", "twitter.com", "t.co", "mobile.twitter.com",
    # Xiaohongshu / RedNote
    "xhslink.com", "xiaohongshu.com", "rednote.com",
    # Facebook
    "facebook.com", "fb.watch",
    # Instagram
    "instagram.com", "instagr.am",
    # Threads
    "threads.com", "threads.net",
    # Apple Podcasts
    "podcasts.apple.com",
    # Apple Music (official metadata + 30s preview)
    "music.apple.com",
    # WeChat Official Account articles
    "mp.weixin.qq.com",
)


def is_supported_url(url: str, extra_domains: Iterable[str] = ()) -> bool:
    """True if the URL host equals or is a subdomain of a supported domain.

    Matching is on a label boundary: ``m.youtube.com`` matches ``youtube.com``
    but ``notyoutube.com`` does not.
    """
    try:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    domains = [d.strip().lower().lstrip(".") for d in (*SUPPORTED_DOMAINS, *extra_domains)]
    return any(d and (host == d or host.endswith("." + d)) for d in domains)


def filter_supported_urls(urls: Iterable[str], extra_domains: Iterable[str] = ()) -> list[str]:
    extra = list(extra_domains)
    return [u for u in urls if is_supported_url(u, extra)]
