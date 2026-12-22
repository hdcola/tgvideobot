import json
from urllib.parse import quote

import httpx

from tgvideobot.downloaders import XiaohongshuDownloader, build_registry
from tgvideobot.downloaders.xiaohongshu import to_xiaohongshu_host, unwrap_login_redirect
from tgvideobot.models import FileTooLargeError, MediaResult
import pytest

SHORT = "https://xhslink.com/o/abc"
NID = "6b29a37a000000002503b197"
REAL = f"https://www.rednote.com/discovery/item/{NID}?xsec_token=T%3D&type=video"
MUA_MARK = "iPhone"


def page(with_video=True, size=100, typ="video"):
    note = {"noteId": NID, "type": typ, "title": "T", "desc": "D",
            "imageList": [{"url": "http://cdn.test/c.jpg"}]}
    if with_video:
        note["video"] = {"media": {"stream": {"h264": [
            {"masterUrl": "http://cdn.test/low.mp4", "height": 480, "width": 270, "size": 10, "duration": 5000},
            {"masterUrl": "http://cdn.test/v.mp4", "backupUrls": ["http://cdn2.test/v.mp4"],
             "height": 1280, "width": 720, "size": size, "duration": 36843},
        ], "h265": []}}}
    state = {"noteData": {"data": {"noteData": note}}, "x": "undefined"}
    body = json.dumps(state).replace('"undefined"', "undefined")
    return f"<html><script>window.__INITIAL_STATE__={body}</script></html>"


def make(video=b"v" * 100, mode="ok", seen=None, size=100):
    """mode: ok | login (desktop-style bounce on rednote then ok on xiaohongshu) | nostate"""
    def h(req: httpx.Request):
        if seen is not None:
            seen.append((str(req.url), req.headers.get("user-agent", "")))
        host, path = req.url.host, req.url.path
        if host == "xhslink.com":
            return httpx.Response(302, headers={"location": REAL})
        if host == "www.rednote.com" and path.startswith("/discovery/item/"):
            if mode == "login":
                return httpx.Response(302, headers={
                    "location": "https://www.rednote.com/login?redirectPath=" + quote(str(req.url), safe="")})
            if mode == "nostate":
                return httpx.Response(200, text="<html>captcha</html>")
            return httpx.Response(200, text=page(size=size))
        if host == "www.rednote.com" and path == "/login":
            return httpx.Response(200, text="<html>login</html>")
        if host == "www.xiaohongshu.com" and path.startswith("/discovery/item/"):
            if mode == "nostate":
                return httpx.Response(200, text="<html>captcha</html>")
            return httpx.Response(200, text=page(size=size))
        if path == "/v.mp4":
            return httpx.Response(200, content=video)
        if path == "/c.jpg":
            return httpx.Response(200, content=b"img")
        return httpx.Response(404)
    return httpx.AsyncClient(transport=httpx.MockTransport(h), follow_redirects=True)


class FakeYt:
    def __init__(self):
        self.called = False

    async def download(self, url, out_dir, cb, max_file_bytes=None):
        self.called = True
        return MediaResult(items=[], source="yt")


def test_url_helpers():
    d = XiaohongshuDownloader()
    for u in (SHORT, "https://www.xiaohongshu.com/explore/x", "https://www.rednote.com/login", "https://xhslink.com/a/b"):
        assert d.can_handle(u)
    assert not d.can_handle("https://example.com/xiaohongshu.com")
    login = "https://www.rednote.com/login?redirectPath=" + quote(REAL, safe="")
    assert unwrap_login_redirect(login) == REAL
    assert unwrap_login_redirect(REAL) == REAL
    assert to_xiaohongshu_host(REAL).startswith("https://www.xiaohongshu.com/discovery/item/")


async def test_short_link_ssr_ok(tmp_path):
    seen = []
    async with make(seen=seen) as c:
        d = XiaohongshuDownloader(client=c)
        d._ytdlp = FakeYt()
        r = await d.download(SHORT, tmp_path)
    assert r.source == "xiaohongshu" and r.title == "T"
    it = r.items[0]
    assert it.path.read_bytes() == b"v" * 100 and it.height == 1280 and abs(it.duration - 36.843) < 1e-6
    assert it.thumbnail.exists()
    assert not d._ytdlp.called
    assert all(MUA_MARK in ua for _, ua in seen)


async def test_login_redirect_restored(tmp_path):
    seen = []
    async with make(mode="login", seen=seen) as c:
        d = XiaohongshuDownloader(client=c)
        d._ytdlp = FakeYt()
        login = "https://www.rednote.com/login?redirectPath=" + quote(REAL, safe="")
        r = await d.download(login, tmp_path)
    assert r.source == "xiaohongshu" and not d._ytdlp.called
    # rednote real URL bounced to login again -> xiaohongshu.com variant succeeded
    assert any(u.startswith("https://www.xiaohongshu.com/discovery/item/") for u, _ in seen)


async def test_too_large_estimate_no_fallback(tmp_path):
    async with make(size=10_000) as c:
        d = XiaohongshuDownloader(client=c)
        d._ytdlp = FakeYt()
        with pytest.raises(FileTooLargeError):
            await d.download(SHORT, tmp_path, max_file_bytes=1000)
    assert not d._ytdlp.called and not list(tmp_path.glob("*.mp4"))


async def test_too_large_during_stream(tmp_path):
    async with make(video=b"v" * 5000, size=0) as c:
        d = XiaohongshuDownloader(client=c)
        d._ytdlp = FakeYt()
        with pytest.raises(FileTooLargeError):
            await d.download(SHORT, tmp_path, max_file_bytes=1000)
    assert not d._ytdlp.called and not list(tmp_path.glob("*.mp4"))


async def test_failure_falls_back_to_ytdlp(tmp_path, caplog):
    async with make(mode="nostate") as c:
        d = XiaohongshuDownloader(client=c)
        d._ytdlp = FakeYt()
        with caplog.at_level("WARNING"):
            r = await d.download(SHORT, tmp_path)
    assert d._ytdlp.called and r.source == "yt"
    assert "falling back to yt-dlp" in caplog.text and "no __INITIAL_STATE__" in caplog.text


def test_registered_before_ytdlp():
    from tgvideobot.config import Settings
    reg = build_registry(Settings(BOT_TOKEN="x")) if "BOT_TOKEN" in Settings.model_fields else None
    if reg is None:
        pytest.skip("Settings signature differs")
    names = [d.name for d in reg.candidates(SHORT)]
    assert names[0] == "xiaohongshu"
