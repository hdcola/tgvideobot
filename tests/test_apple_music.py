from unittest.mock import MagicMock

import httpx
import pytest

from tgvideobot.bot import build_rich_audio_message
from tgvideobot.config import Settings
from tgvideobot.downloaders import AppleMusicDownloader, build_registry
from tgvideobot.models import FileTooLargeError, MediaItem, MediaResult, NoFallbackDownloadError
from tgvideobot.urls import is_supported_url

URL = "https://music.apple.com/ca/album/%E4%B8%8D/6838179761?i=6838179762"
SONG_URL = "https://music.apple.com/us/song/some-title/6838179762"
TRACK = {
    "wrapperType": "track", "kind": "song", "trackId": 6838179762, "trackName": "不被允许哭泣的鸟-",
    "artistName": "糯米Nomi", "collectionName": "专辑X", "primaryGenreName": "Mandopop",
    "trackTimeMillis": 205714,
    "artworkUrl100": "https://img.example.com/a/100x100bb.jpg",
    "previewUrl": "https://aud.example.com/p.m4a",
}


def handler(calls=None, track=TRACK, results=None, size=1000, head_len=None):
    def h(req: httpx.Request):
        if calls is not None:
            calls.append((req.method, str(req.url)))
        if req.url.host == "itunes.apple.com":
            return httpx.Response(200, json={"results": [track] if results is None else results})
        if req.url.host == "aud.example.com":
            if req.method == "HEAD":
                return httpx.Response(200, headers={"content-length": str(head_len or size), "content-type": "audio/x-m4p"})
            return httpx.Response(200, content=b"a" * size, headers={"content-type": "audio/x-m4p"})
        if req.url.host == "img.example.com":
            return httpx.Response(200, content=b"jpg")
        return httpx.Response(404)
    return h


async def run(h, tmp_path, url=URL, **kw):
    async with httpx.AsyncClient(transport=httpx.MockTransport(h), follow_redirects=True) as c:
        return await AppleMusicDownloader(client=c).download(url, tmp_path, **kw)


def test_can_handle_and_registry():
    d = AppleMusicDownloader()
    assert d.can_handle(URL) and is_supported_url(URL)
    assert not d.can_handle("https://podcasts.apple.com/ca/podcast/x/id1?i=2")
    reg = build_registry(Settings(_env_file=None, BOT_TOKEN="x"))
    names = [c.name for c in reg.candidates(URL)]
    assert names.index("apple-music") < names.index("yt-dlp")


async def test_album_only_raises(tmp_path):
    with pytest.raises(NoFallbackDownloadError, match="单曲链接"):
        await run(handler(), tmp_path, url="https://music.apple.com/ca/album/x/6838179761")


async def test_i_param_success(tmp_path):
    calls = []
    r = await run(handler(calls), tmp_path)
    it = r.items[0]
    assert r.source == "apple-music" and r.author == "糯米Nomi" and r.title == TRACK["trackName"]
    assert it.kind == "audio" and it.duration == 30
    assert it.path.suffix == ".m4a" and it.path.stat().st_size == 1000  # x-m4p -> .m4a
    assert "专辑：专辑X" in r.text and "流派：Mandopop" in r.text and "完整时长：3:25" in r.text
    assert "30 秒官方试听片段，完整版请点下方原帖。" in r.text
    assert it.thumbnail and it.thumbnail.exists()
    assert any("600x600bb" in u for _, u in calls)
    assert "id=6838179762" in calls[0][1] and "country=ca" in calls[0][1]


async def test_song_path(tmp_path):
    calls = []
    r = await run(handler(calls), tmp_path, url=SONG_URL)
    assert r.items[0].kind == "audio" and "id=6838179762" in calls[0][1] and "country=us" in calls[0][1]


async def test_not_found_retries_without_country(tmp_path):
    calls = []
    with pytest.raises(NoFallbackDownloadError, match="未找到"):
        await run(handler(calls, results=[]), tmp_path)
    itunes = [u for _, u in calls if "itunes" in u]
    assert len(itunes) == 2 and "country" not in itunes[1]


async def test_no_preview_photo_card(tmp_path):
    t = {k: v for k, v in TRACK.items() if k != "previewUrl"}
    r = await run(handler(track=t), tmp_path)
    it = r.items[0]
    assert it.kind == "photo" and it.path.exists() and "暂无" in r.text


async def test_too_large(tmp_path):
    with pytest.raises(FileTooLargeError):
        await run(handler(head_len=5000), tmp_path, max_file_bytes=2000)


def test_rich_audio_block(tmp_path):
    from aiogram.client.session.aiohttp import AiohttpSession
    a = tmp_path / "a.m4a"
    a.write_bytes(b"aaa")
    it = MediaItem(path=a, duration=30, kind="audio")
    r = MediaResult(items=[it], title="t", author="x", text="专辑：y\n30 秒官方试听片段，完整版请点下方原帖。", source_url=URL)
    rm = build_rich_audio_message(r, it)
    assert type(rm.blocks[0]).__name__ == "InputRichBlockAudio"
    files = {}
    AiohttpSession().prepare_value(rm, bot=MagicMock(), files=files, _dumps_json=False)
    assert len(files) == 1
