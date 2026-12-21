from __future__ import annotations

import re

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
