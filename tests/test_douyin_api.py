import httpx
import pytest

from tgvideobot.downloaders import DouyinApiDownloader
from tgvideobot.models import DownloadError, FileTooLargeError

URL = "https://v.douyin.com/abc/"
API = "http://api"


def content(**video_over):
    video = {"url": "http://cdn1/v.mp4", "urls": ["http://cdn1/v.mp4", "http://cdn2/v.mp4"],
             "width": 720, "height": 1280, "size_bytes": None, "watermark": False}
    video.update(video_over)
    return {
        "platform": "douyin", "content_id": "7717944598329172386", "kind": "video",
        "title": "T", "duration_ms": 5500,
        "media": {"covers": [{"url": "http://cdn/c.jpg"}], "video": video, "streams": [],
                  "access": {"referer": "https://www.douyin.com/", "session_bound": False}},
    }


def envelope(data):
    return {"success": True, "data": data, "error": None, "meta": {"request_id": "r"}}


def make_handler(parse_resp, seen=None, cdn1_status=200, video=b"video-bytes"):
    def handler(request: httpx.Request):
        if seen is not None:
            seen.append(request)
        p = request.url.path
        if p == "/api/v1/parse":
            return parse_resp
        if p == "/api/v1/tasks/tid":
            return httpx.Response(200, json=envelope(
                {"task_id": "tid", "state": "done", "data": content()}))
        if request.url.host == "cdn1" and p == "/v.mp4":
            return httpx.Response(cdn1_status, content=video if cdn1_status == 200 else b"")
        if request.url.host == "cdn2" and p == "/v.mp4":
            return httpx.Response(200, content=video)
        if p == "/c.jpg":
            return httpx.Response(200, content=b"img")
        return httpx.Response(404)
    return handler


async def run(handler, tmp_path, **kw):
    dl_kw = {k: kw.pop(k) for k in ("max_file_bytes",) if k in kw}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        d = DouyinApiDownloader(API, client=c, **kw)
        return await d.download(URL, tmp_path, **dl_kw)


async def test_download_ok_sends_key_referer_ua(tmp_path):
    seen = []
    h = make_handler(httpx.Response(200, json=envelope(content())), seen)
    r = await run(h, tmp_path, api_key="k")
    assert r.source == "douyin-api" and r.title == "T"
    it = r.items[0]
    assert it.path.read_bytes() == b"video-bytes" and it.path.name == "7717944598329172386.mp4"
    assert (it.width, it.height, it.duration) == (720, 1280, 5.5)
    assert it.thumbnail.exists()
    parse = seen[0]
    assert parse.method == "POST" and parse.headers["x-api-key"] == "k"
    assert parse.url.params["wait"] == "25"
    media = [q for q in seen if q.url.path == "/v.mp4"][0]
    assert media.headers["referer"] == "https://www.douyin.com/"
    assert "Mozilla" in media.headers["user-agent"]
    assert "x-api-key" not in media.headers  # never leak the key to the CDN


async def test_mirror_fallback(tmp_path):
    h = make_handler(httpx.Response(200, json=envelope(content())), cdn1_status=403)
    r = await run(h, tmp_path)
    assert r.items[0].path.read_bytes() == b"video-bytes"


async def test_202_then_poll(tmp_path):
    h = make_handler(httpx.Response(202, json=envelope({"task_id": "tid", "state": "queued"})))
    r = await run(h, tmp_path, poll_interval=0)
    assert r.title == "T"


async def test_skips_watermarked_stream(tmp_path):
    c = content(watermark=True, url="http://cdn1/wm.mp4", urls=[])
    c["media"]["streams"] = [{"url": "http://cdn2/v.mp4", "urls": [], "watermark": False}]
    h = make_handler(httpx.Response(200, json=envelope(c)))
    r = await run(h, tmp_path)
    assert r.items[0].path.read_bytes() == b"video-bytes"


async def test_error_envelope(tmp_path):
    body = {"success": False, "data": None, "error": {"code": "UPSTREAM_ERROR", "message": "x"}}
    h = make_handler(httpx.Response(503, json=body))
    with pytest.raises(DownloadError, match="UPSTREAM_ERROR"):
        await run(h, tmp_path)


async def test_http_500_no_json(tmp_path):
    with pytest.raises(DownloadError):
        await run(make_handler(httpx.Response(500, text="boom")), tmp_path)


async def test_task_failed(tmp_path):
    def h(request):
        if request.url.path == "/api/v1/parse":
            return httpx.Response(202, json=envelope({"task_id": "tid", "state": "queued"}))
        return httpx.Response(200, json=envelope(
            {"state": "failed", "error": {"code": "NO_IDENTITY", "message": "m"}}))
    with pytest.raises(DownloadError, match="NO_IDENTITY"):
        await run(h, tmp_path, poll_interval=0)


async def test_missing_video(tmp_path):
    c = content(); c["media"]["video"] = None
    with pytest.raises(DownloadError):
        await run(make_handler(httpx.Response(200, json=envelope(c))), tmp_path)


async def test_too_large_by_size_hint_skips_download(tmp_path):
    seen = []
    h = make_handler(httpx.Response(200, json=envelope(content(size_bytes=10_000))), seen)
    with pytest.raises(FileTooLargeError) as ei:
        await run(h, tmp_path, max_file_bytes=1000)
    assert ei.value.is_estimate
    assert not any(q.url.path == "/v.mp4" for q in seen)


async def test_too_large_actual_cleans_file(tmp_path):
    h = make_handler(httpx.Response(200, json=envelope(content())), video=b"x" * 5000)
    with pytest.raises(FileTooLargeError):
        await run(h, tmp_path, max_file_bytes=1000)
    assert not list(tmp_path.glob("*.mp4"))


def test_can_handle_gating():
    assert not DouyinApiDownloader(None).can_handle(URL)
    assert not DouyinApiDownloader(API).can_handle("https://youtube.com/x")
    assert DouyinApiDownloader(API).can_handle(URL)
