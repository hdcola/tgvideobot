import httpx
import pytest

from tgvideobot.downloaders import ThreadsDownloader, build_registry
from tgvideobot.config import Settings
from tgvideobot.models import DownloadError, FileTooLargeError, NoFallbackDownloadError
from tgvideobot.urls import is_supported_url

SHARE = "https://www.threads.com/share/HRFzWEWrH"
POST = "https://www.threads.com/@reyan0316/post/DhQUSNvjUPL"


def page(desc="hello &amp; world", images=(), videos=(), title="Jasmine Lin (&#064;reyan0316) on Threads"):
    m = [f'<meta property="og:title" content="{title}" />',
         f'<meta property="og:description" content="{desc}" />',
         f'<meta property="og:url" content="{POST}?xmt=1&amp;slof=1" />']
    m += [f'<meta property="og:image" content="{u}" />' for u in images]
    m += [f'<meta property="og:video" content="{u}" />' for u in videos]
    return "<html><head>" + "".join(m) + "</head></html>"


def embed(text="full text<br/>line2", videos=(), images=()):
    body = f'<span class="BodyTextContainer"><span>{text}</span></span>'
    media = "".join(f'<div class="SoloMediaContainer"><video><source src="{v}" /></video></div>' for v in videos)
    media += "".join(f'<div class="SingleInnerMediaContainer"><img class="img" src="{i}" /></div>' for i in images)
    return ('<body><div class="AvatarContainer"><img src="https://cdn/avatar.jpg" /></div>'
            f'<div class="BodyContainer">{body}{media}</div></body>')


def make(og_html, embed_html=None, media=b"bytes", calls=None, embed_status=200):
    def h(req: httpx.Request):
        if calls is not None:
            calls.append((str(req.url), req.headers.get("user-agent")))
        u = req.url
        if u.path == "/share/HRFzWEWrH":
            return httpx.Response(302, headers={"location": POST + "?xmt=abc&slof=1"})
        if u.path.endswith("/embed"):
            return httpx.Response(embed_status, text=embed_html or "<html></html>")
        if u.host == "www.threads.com":
            return httpx.Response(200, text=og_html)
        return httpx.Response(200, content=media)
    return h


async def run(handler, tmp_path, url=SHARE, **kw):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
        return await ThreadsDownloader(client=c).download(url, tmp_path, **kw)


def test_can_handle_and_supported():
    d = ThreadsDownloader()
    for u in [SHARE, "https://threads.net/@a/post/1", "https://www.threads.net/@a/post/1"]:
        assert d.can_handle(u) and is_supported_url(u)
    assert not d.can_handle("https://notthreads.com/x")
    assert not d.can_handle("https://x.com/a/status/1")


def test_registry_order():
    reg = build_registry(Settings(_env_file=None, BOT_TOKEN="x"))
    names = [c.name for c in reg.candidates(SHARE)]
    assert names[0] == "threads" and names.index("threads") < names.index("yt-dlp")


async def test_redirect_text_author(tmp_path):
    calls = []
    r = await run(make(page(images=["https://cdn/a.jpg"]), embed(), calls=calls), tmp_path)
    assert r.author == "Jasmine Lin (@reyan0316)"
    assert r.author_url == "https://www.threads.com/@reyan0316"
    assert r.source_url == POST
    assert r.text == "full text\nline2"  # embed caption preferred
    assert r.source == "threads"
    assert "facebookexternalhit" in calls[0][1]


async def test_og_text_fallback_when_embed_missing(tmp_path):
    r = await run(make(page(desc="a &lt;b&gt; &amp; c"), embed_status=404), tmp_path)
    assert r.text == "a <b> & c"
    assert r.items == []


async def test_handle_from_title_only(tmp_path):
    def h(req):
        if req.url.path.endswith("/embed"):
            return httpx.Response(404)
        return httpx.Response(200, text=page())
    r = await run(h, tmp_path, url="https://www.threads.com/t/xyz")
    assert r.author_url == "https://www.threads.com/@reyan0316"


async def test_single_and_multi_og_image(tmp_path):
    r = await run(make(page(images=["https://cdn/a.jpg?x=1"]), embed_status=404), tmp_path)
    assert [i.kind for i in r.items] == ["photo"] and r.items[0].path.read_bytes() == b"bytes"
    r = await run(make(page(images=["https://cdn/a.jpg", "https://cdn/b.png"]), embed_status=404), tmp_path)
    assert len(r.items) == 2


async def test_embed_carousel_images_skip_avatar(tmp_path):
    e = embed(images=["https://cdn/1.jpg", "https://cdn/2.jpg", "https://cdn/3.jpg"])
    r = await run(make(page(images=["https://cdn/share.jpg"]), e), tmp_path)
    assert len(r.items) == 3 and all(i.kind == "photo" for i in r.items)


async def test_image_failure_skipped(tmp_path):
    def h(req):
        if req.url.host == "cdn" and req.url.path == "/bad.jpg":
            return httpx.Response(403)
        return make(page(images=["https://cdn/bad.jpg", "https://cdn/ok.jpg"]), embed_status=404)(req)
    r = await run(h, tmp_path)
    assert len(r.items) == 1


async def test_embed_video(tmp_path):
    r = await run(make(page(), embed(videos=["https://cdn/v.mp4?a=1&amp;b=2"]), media=b"V" * 100), tmp_path)
    assert [i.kind for i in r.items] == ["video"]
    assert r.items[0].path.stat().st_size == 100


async def test_og_video(tmp_path):
    r = await run(make(page(videos=["https://cdn/v.mp4"]), embed_status=404), tmp_path)
    assert [i.kind for i in r.items] == ["video"]


async def test_video_too_large(tmp_path):
    h = make(page(), embed(videos=["https://cdn/v.mp4"]), media=b"V" * 100)
    with pytest.raises(FileTooLargeError):
        await run(h, tmp_path, max_file_bytes=10)
    assert not list(tmp_path.glob("*.mp4"))


async def test_timeout_retry(monkeypatch, tmp_path):
    async def nosleep(_): pass
    monkeypatch.setattr("asyncio.sleep", nosleep)
    n = {"c": 0}
    inner = make(page(), embed_status=404)

    def h(req):
        n["c"] += 1
        if n["c"] < 3:
            raise httpx.ConnectTimeout("slow")
        return inner(req)
    r = await run(h, tmp_path)
    assert r.text == "hello & world"


async def test_timeout_exhausted_keeps_class_name(monkeypatch, tmp_path):
    async def nosleep(_): pass
    monkeypatch.setattr("asyncio.sleep", nosleep)

    def h(req):
        raise httpx.ReadTimeout("nope")
    with pytest.raises(DownloadError, match="ReadTimeout: nope"):
        await run(h, tmp_path)


async def test_no_og_errors(tmp_path):
    with pytest.raises(DownloadError):
        await run(lambda req: httpx.Response(200, text="<html></html>"), tmp_path)


async def test_embed_thread_not_available(tmp_path):
    with pytest.raises(NoFallbackDownloadError, match="不公开、已删除或暂不可用"):
        await run(make(page(), "<html><body>Thread NOT available</body></html>"), tmp_path)


async def test_empty_handle_shell(tmp_path):
    og = ('<html><head><meta property="og:title" content="Threads" />'
          '<meta property="og:url" content="https://www.threads.com/@/post/D-6nwXyNA" /></head></html>')
    with pytest.raises(NoFallbackDownloadError, match="不公开、已删除或暂不可用"):
        await run(make(og), tmp_path, url="https://www.threads.com/@/post/D-6nwXyNA")
