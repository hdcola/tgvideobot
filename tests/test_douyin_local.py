import json

import httpx
import pytest

from tgvideobot.downloaders import DouyinLocalDownloader
from tgvideobot.models import FileTooLargeError, MediaResult

SHORT = "https://v.douyin.com/abc/"
VID = "7717944598329172386"


def page(with_data=True, play="https://aweme.snssdk.com/aweme/v1/playwm/?video_id=x&ratio=720p"):
    data = {"loaderData": {"video_(id)/page": {"videoInfoRes": {"item_list": [{
        "aweme_id": VID, "desc": "T",
        "video": {"play_addr": {"url_list": [play]}, "cover": {"url_list": ["https://cdn/c.jpg"]},
                  "width": 720, "height": 1280, "duration": 5000}}]}}}}
    body = f"window._ROUTER_DATA = {json.dumps(data)}</script>" if with_data else "<html>captcha</html>"
    return f"<html><script>{body}"


def make(video=b"v" * 100, with_data=True, seen=None):
    def h(req: httpx.Request):
        if seen is not None:
            seen.append(str(req.url))
        if req.url.host == "v.douyin.com":
            return httpx.Response(302, headers={"location": f"https://www.iesdouyin.com/share/video/{VID}/?x=1"})
        if req.url.host == "www.iesdouyin.com":
            return httpx.Response(200, text=page(with_data))
        if req.url.path == "/aweme/v1/play/":
            return httpx.Response(200, content=video)
        if req.url.path == "/c.jpg":
            return httpx.Response(200, content=b"img")
        return httpx.Response(404)
    return httpx.AsyncClient(transport=httpx.MockTransport(h), follow_redirects=True)


class FakeYt:
    def __init__(self):
        self.called = False

    async def download(self, url, out_dir, cb, max_file_bytes=None):
        self.called = True
        return MediaResult(items=[], source="yt")


async def test_ok_redirect_and_nowatermark(tmp_path):
    seen = []
    async with make(seen=seen) as c:
        d = DouyinLocalDownloader(client=c)
        d._ytdlp = FakeYt()
        r = await d.download(SHORT, tmp_path)
    assert r.source == "douyin-local" and r.title == "T"
    it = r.items[0]
    assert it.path.read_bytes() == b"v" * 100 and it.duration == 5.0 and it.width == 720
    assert it.thumbnail.exists()
    assert any("/aweme/v1/play/" in u for u in seen) and not any("playwm" in u for u in seen)
    assert not d._ytdlp.called


async def test_too_large_after_download_no_fallback(tmp_path):
    async with make(video=b"v" * 100) as c:
        d = DouyinLocalDownloader(client=c)
        d._ytdlp = FakeYt()
        with pytest.raises(FileTooLargeError):
            await d.download(SHORT, tmp_path, max_file_bytes=10)
    assert not d._ytdlp.called
    assert not list(tmp_path.glob("*.mp4"))


async def test_parse_failure_falls_back(tmp_path, caplog):
    async with make(with_data=False) as c:
        d = DouyinLocalDownloader(client=c)
        d._ytdlp = FakeYt()
        r = await d.download(SHORT, tmp_path)
    assert d._ytdlp.called and r.source == "yt"
    assert "falling back to yt-dlp" in caplog.text


async def test_download_http_error_falls_back(tmp_path):
    def h(req):
        if req.url.host == "v.douyin.com":
            return httpx.Response(302, headers={"location": f"https://www.iesdouyin.com/share/video/{VID}/"})
        if req.url.host == "www.iesdouyin.com":
            return httpx.Response(200, text=page())
        return httpx.Response(403)
    async with httpx.AsyncClient(transport=httpx.MockTransport(h), follow_redirects=True) as c:
        d = DouyinLocalDownloader(client=c)
        d._ytdlp = FakeYt()
        await d.download(SHORT, tmp_path)
    assert d._ytdlp.called
