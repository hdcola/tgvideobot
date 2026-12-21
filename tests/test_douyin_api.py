import httpx
import pytest

from tgvideobot.downloaders import DouyinApiDownloader
from tgvideobot.models import DownloadError

URL = "https://v.douyin.com/abc/"


def handler(request: httpx.Request):
    if request.url.path == "/parse":
        return httpx.Response(200, json={"id": "123", "video_url": "http://cdn/v.mp4",
                                         "title": "T", "cover": "http://cdn/c.jpg",
                                         "duration": 5, "width": 720, "height": 1280})
    if request.url.path == "/v.mp4":
        return httpx.Response(200, content=b"video-bytes")
    if request.url.path == "/c.jpg":
        return httpx.Response(200, content=b"img")
    return httpx.Response(404)


async def test_download_ok(tmp_path):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        d = DouyinApiDownloader("http://api", client=c)
        assert d.can_handle(URL)
        r = await d.download(URL, tmp_path)
    assert r.source == "douyin-api" and r.title == "T"
    assert r.items[0].path.read_bytes() == b"video-bytes"
    assert r.items[0].width == 720 and r.items[0].thumbnail.exists()


async def test_api_error(tmp_path):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as c:
        with pytest.raises(DownloadError):
            await DouyinApiDownloader("http://api", client=c).download(URL, tmp_path)


async def test_missing_video_url(tmp_path):
    t = httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    async with httpx.AsyncClient(transport=t) as c:
        with pytest.raises(DownloadError):
            await DouyinApiDownloader("http://api", client=c).download(URL, tmp_path)


def test_can_handle_gating():
    assert not DouyinApiDownloader(None).can_handle(URL)
    assert not DouyinApiDownloader("http://api").can_handle("https://youtube.com/x")
