import json

import httpx
import pytest

from tgvideobot.config import Settings
from tgvideobot.downloaders import InstagramDownloader, build_registry
from tgvideobot.models import DownloadError

POST = "https://www.instagram.com/p/ABC123/?hl=en&img_index=2"


def embed_html(media: dict) -> str:
    inner = json.dumps({"context": {"type": media.get("__typename")}, "gql_data": {"shortcode_media": media}})
    return '<script>x({"contextJSON":' + json.dumps(inner) + ',"other":1});</script>'


def node(i, video=False):
    return {"is_video": video, "display_url": f"https://cdn.example/img{i}.jpg?x=1",
            "dimensions": {"width": 1440, "height": 960}}


def sidecar(n=3, video_at=None):
    return {
        "__typename": "GraphSidecar",
        "owner": {"username": "concord_academy", "full_name": "Concord Academy"},
        "edge_media_to_caption": {"edges": [{"node": {"text": "hello caption"}}]},
        "edge_sidecar_to_children": {"edges": [{"node": node(i, i == video_at)} for i in range(1, n + 1)]},
    }


def make(page, fail=(), status=200, calls=None):
    def h(req: httpx.Request):
        if calls is not None:
            calls.append(str(req.url))
        if req.url.path.endswith("/embed/captioned/"):
            return httpx.Response(status, text=page)
        if req.url.path in fail:
            return httpx.Response(404)
        return httpx.Response(200, content=b"img" + req.url.path.encode())
    return h


async def run(handler, tmp_path, url=POST, **kw):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
        return await InstagramDownloader(client=c).download(url, tmp_path, **kw)


def test_can_handle():
    d = InstagramDownloader()
    assert d.can_handle(POST)
    assert d.can_handle("https://instagram.com/user/p/ABC123/")
    for u in ["https://www.instagram.com/reel/ABC123/", "https://www.instagram.com/reels/ABC123/",
              "https://www.instagram.com/tv/ABC123/", "https://www.instagram.com/stories/u/123/",
              "https://notinstagram.com/p/ABC123/"]:
        assert not d.can_handle(u)


def test_registry_order():
    reg = build_registry(Settings(_env_file=None, BOT_TOKEN="x"))
    assert [c.name for c in reg.candidates(POST)][0] == "instagram"
    assert [c.name for c in reg.candidates(POST)][-1] == "yt-dlp"
    assert "instagram" not in [c.name for c in reg.candidates("https://www.instagram.com/reel/ABC123/")]


async def test_sidecar(tmp_path):
    calls = []
    r = await run(make(embed_html(sidecar()), calls=calls), tmp_path)
    assert calls[0] == "https://www.instagram.com/p/ABC123/embed/captioned/"
    assert r.author == "Concord Academy (@concord_academy)"
    assert r.author_url == "https://www.instagram.com/concord_academy/"
    assert r.text == "hello caption"
    assert r.source_url == "https://www.instagram.com/p/ABC123/"
    assert r.source == "instagram"
    assert len(r.items) == 3 and all(i.kind == "photo" and i.path.exists() for i in r.items)
    assert (r.items[0].width, r.items[0].height) == (1440, 960)


async def test_single_image_username_only(tmp_path):
    m = {"__typename": "GraphImage", "display_url": "https://cdn.example/a.jpg",
         "owner": {"username": "bob"}, "edge_media_to_caption": {"edges": []}}
    r = await run(make(embed_html(m)), tmp_path)
    assert r.author == "@bob" and r.text is None and len(r.items) == 1


@pytest.mark.parametrize("media", [
    {"__typename": "GraphVideo", "is_video": True},
    sidecar(3, video_at=2),
])
async def test_video_falls_back(tmp_path, media):
    with pytest.raises(DownloadError, match="falling back to yt-dlp"):
        await run(make(embed_html(media)), tmp_path)


async def test_failed_image_skipped_and_dedup(tmp_path):
    m = sidecar(3)
    m["edge_sidecar_to_children"]["edges"].append({"node": node(1)})  # duplicate
    r = await run(make(embed_html(m), fail=("/img2.jpg",)), tmp_path)
    assert len(r.items) == 2


async def test_all_images_fail(tmp_path):
    with pytest.raises(DownloadError):
        await run(make(embed_html(sidecar(2)), fail=("/img1.jpg", "/img2.jpg")), tmp_path)


async def test_max_file_bytes_skips(tmp_path):
    with pytest.raises(DownloadError):
        await run(make(embed_html(sidecar(2))), tmp_path, max_file_bytes=3)


@pytest.mark.parametrize("page,status", [("<html>nothing</html>", 200),
                                         ('{"contextJSON":"{not json"}', 200),
                                         ("", 404)])
async def test_parse_failure_falls_back(tmp_path, page, status):
    with pytest.raises(DownloadError):
        await run(make(page, status=status), tmp_path)
