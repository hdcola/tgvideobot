import json
from urllib.parse import quote

import httpx

from tgvideobot.downloaders import XiaohongshuDownloader, build_registry
from tgvideobot.downloaders.xiaohongshu import to_xiaohongshu_host, unwrap_login_redirect
from tgvideobot.models import DownloadError, FileTooLargeError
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
        r = await d.download(SHORT, tmp_path)
    assert r.source == "xiaohongshu" and r.title == "T"
    it = r.items[0]
    assert it.path.read_bytes() == b"v" * 100 and it.height == 1280 and abs(it.duration - 36.843) < 1e-6
    assert it.thumbnail.exists()
    assert all(MUA_MARK in ua for _, ua in seen)


async def test_login_redirect_restored(tmp_path):
    seen = []
    async with make(mode="login", seen=seen) as c:
        d = XiaohongshuDownloader(client=c)
        login = "https://www.rednote.com/login?redirectPath=" + quote(REAL, safe="")
        r = await d.download(login, tmp_path)
    assert r.source == "xiaohongshu"
    # rednote real URL bounced to login again -> xiaohongshu.com variant succeeded
    assert any(u.startswith("https://www.xiaohongshu.com/discovery/item/") for u, _ in seen)


async def test_too_large_estimate_no_fallback(tmp_path):
    async with make(size=10_000) as c:
        d = XiaohongshuDownloader(client=c)
        with pytest.raises(FileTooLargeError):
            await d.download(SHORT, tmp_path, max_file_bytes=1000)
    assert not list(tmp_path.glob("*.mp4"))


async def test_too_large_during_stream(tmp_path):
    async with make(video=b"v" * 5000, size=0) as c:
        d = XiaohongshuDownloader(client=c)
        with pytest.raises(FileTooLargeError):
            await d.download(SHORT, tmp_path, max_file_bytes=1000)
    assert not list(tmp_path.glob("*.mp4"))


async def test_native_failure_raises_downloaderror_no_inner_ytdlp(tmp_path):
    async with make(mode="nostate") as c:
        d = XiaohongshuDownloader(client=c)
        assert not hasattr(d, "_ytdlp")  # registry owns the single yt-dlp fallback
        with pytest.raises(DownloadError, match="no __INITIAL_STATE__"):
            await d.download(SHORT, tmp_path)


async def test_timeout_error_message_has_class_name_and_retries(tmp_path):
    calls = []

    def h(req):
        calls.append(1)
        raise httpx.ReadTimeout("")  # str(exc) == ""

    async with httpx.AsyncClient(transport=httpx.MockTransport(h), follow_redirects=True) as c:
        d = XiaohongshuDownloader(client=c, attempts=3, backoff=0)
        with pytest.raises(DownloadError, match=r"page request failed: ReadTimeout: "):
            await d.download(SHORT, tmp_path)
    assert len(calls) == 3


async def test_transient_error_retried_then_ok(tmp_path):
    inner = make()
    n = {"c": 0}
    real = inner._transport.handle_async_request

    class Flaky(httpx.AsyncBaseTransport):
        async def handle_async_request(self, req):
            if req.url.host == "xhslink.com":
                n["c"] += 1
                if n["c"] < 3:
                    raise httpx.ConnectTimeout("")
            return await real(req)

    async with httpx.AsyncClient(transport=Flaky(), follow_redirects=True) as c:
        d = XiaohongshuDownloader(client=c, attempts=3, backoff=0)
        r = await d.download(SHORT, tmp_path)
    await inner.aclose()
    assert n["c"] == 3 and r.source == "xiaohongshu"


def test_default_timeout_relaxed():
    t = XiaohongshuDownloader()._timeout
    assert t.connect == 15.0 and t.read == 30.0


def test_registered_before_ytdlp():
    from tgvideobot.config import Settings
    reg = build_registry(Settings(BOT_TOKEN="x")) if "BOT_TOKEN" in Settings.model_fields else None
    if reg is None:
        pytest.skip("Settings signature differs")
    names = [d.name for d in reg.candidates(SHORT)]
    assert names[0] == "xiaohongshu"


def _note_page(imgs, typ="normal", **extra):
    note = {"noteId": NID, "type": typ, "title": "标题", "desc": "正文 #tag",
            "user": {"nickName": "鲁西西"}, "imageList": imgs, **extra}
    state = {"noteData": {"data": {"noteData": note}}}
    return f"<html><script>window.__INITIAL_STATE__={json.dumps(state)}</script></html>"


def _img(n):
    return {"url": f"http://cdn.test/raw{n}.jpg", "urlDefault": None, "urlPre": None,
            "infoList": [{"imageScene": "H5_PRV", "url": f"http://cdn.test/prv{n}.jpg"},
                         {"imageScene": "H5_DTL", "url": f"http://cdn.test/dtl{n}.jpg"}]}


def _img_client(imgs, fail=(), seen=None, **kw):
    def h(req):
        if req.url.host == "xhslink.com":
            return httpx.Response(302, headers={"location": REAL})
        if req.url.host == "www.rednote.com":
            return httpx.Response(200, text=_note_page(imgs, **kw))
        name = req.url.path
        if seen is not None:
            seen.append(name)
        if any(f in name for f in fail):
            return httpx.Response(500)
        return httpx.Response(200, content=name.encode(), headers={"content-type": "image/webp"})
    return httpx.AsyncClient(transport=httpx.MockTransport(h), follow_redirects=True)


async def test_image_note(tmp_path):
    seen = []
    async with _img_client([_img(1), _img(2), _img(2)], seen=seen) as c:
        r = await XiaohongshuDownloader(client=c).download(SHORT, tmp_path)
    assert (r.title, r.author, r.text, r.source_url, r.source) == ("标题", "鲁西西", "正文 #tag", SHORT, "xiaohongshu")
    assert [i.kind for i in r.items] == ["photo", "photo"]  # duplicate removed
    assert seen == ["/dtl1.jpg", "/dtl2.jpg"]  # H5_DTL, never H5_PRV
    assert r.items[0].path.read_bytes() == b"/dtl1.jpg" and r.items[0].path.suffix == ".webp"


async def test_image_url_fallback_and_nickname(tmp_path):
    imgs = [{"url": "http://cdn.test/a.jpg", "infoList": [{"imageScene": "H5_PRV", "url": "http://cdn.test/p.jpg"}]},
            {"urlDefault": "http://cdn.test/b.jpg", "url": None}, {"url": None}]
    page_note = {"user": {"nickname": "lower"}}
    async with _img_client(imgs, **page_note) as c:
        r = await XiaohongshuDownloader(client=c).download(SHORT, tmp_path)
    assert r.author == "lower" and len(r.items) == 2


async def test_image_note_skips_failed_image(tmp_path):
    async with _img_client([_img(1), _img(2), _img(3)], fail=("dtl2",)) as c:
        r = await XiaohongshuDownloader(client=c, attempts=1, backoff=0).download(SHORT, tmp_path)
    assert len(r.items) == 2


async def test_note_without_video_or_images_errors(tmp_path):
    async with _img_client([]) as c:
        with pytest.raises(DownloadError, match="neither video nor images"):
            await XiaohongshuDownloader(client=c).download(SHORT, tmp_path)
