from pathlib import Path

import pytest

from tgvideobot.downloaders import DownloaderRegistry
from tgvideobot.models import DownloadError, MediaItem, MediaResult


class Fake:
    def __init__(self, name, match=True, fail=False):
        self.name, self.match, self.fail, self.calls = name, match, fail, 0

    def can_handle(self, url):
        return self.match

    async def download(self, url, out_dir, progress_cb=None):
        self.calls += 1
        if self.fail:
            raise RuntimeError("boom")
        return MediaResult(items=[MediaItem(path=Path("x.mp4"))], source=self.name)


async def test_routes_only_matching():
    a, b = Fake("a", match=False), Fake("b")
    r = await DownloaderRegistry([a, b]).download("http://x", Path("."))
    assert r.source == "b" and a.calls == 0


async def test_fallback_on_failure():
    a, b = Fake("a", fail=True), Fake("b")
    r = await DownloaderRegistry([a, b]).download("http://x", Path("."))
    assert r.source == "b" and a.calls == 1 and b.calls == 1


async def test_all_fail_and_no_match():
    with pytest.raises(DownloadError):
        await DownloaderRegistry([Fake("a", fail=True)]).download("u", Path("."))
    with pytest.raises(DownloadError):
        await DownloaderRegistry([Fake("a", match=False)]).download("u", Path("."))
