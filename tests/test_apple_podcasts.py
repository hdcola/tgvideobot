from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from tgvideobot.bot import build_rich_audio_message, make_uploader, send_audio_result
from tgvideobot.config import Settings
from tgvideobot.downloaders import ApplePodcastsDownloader, build_registry
from tgvideobot.models import FileTooLargeError, MediaItem, MediaResult, NoFallbackDownloadError, DownloadError
from tgvideobot.pipeline import Job
from tgvideobot.urls import is_supported_url

URL = "https://podcasts.apple.com/ca/podcast/%E6%B6%A8/id1581562566?i=1000807932565"
AUDIO = "https://cdn.example.com/ep.m4a"
ART = "https://img.example.com/art600.jpg"
EP = {
    "trackId": 1000807932565, "trackName": "涨乐早点听", "collectionName": "涨乐",
    "description": "d" * 300, "trackTimeMillis": 185000, "episodeUrl": AUDIO, "artworkUrl600": ART,
}


def handler(calls=None, size=1000, results=None, art_ok=True, head_len=None):
    def h(req: httpx.Request):
        if calls is not None:
            calls.append((req.method, str(req.url)))
        if req.url.host == "itunes.apple.com":
            return httpx.Response(200, json={"results": [{"kind": "podcast"}, EP] if results is None else results})
        if req.url.host == "cdn.example.com":
            if req.method == "HEAD":
                return httpx.Response(200, headers={"content-length": str(head_len or size), "content-type": "audio/mp4"})
            return httpx.Response(200, content=b"a" * size, headers={"content-type": "audio/mp4"})
        if req.url.host == "img.example.com":
            return httpx.Response(200 if art_ok else 404, content=b"jpg")
        return httpx.Response(404)
    return h


async def run(h, tmp_path, url=URL, **kw):
    async with httpx.AsyncClient(transport=httpx.MockTransport(h), follow_redirects=True) as c:
        return await ApplePodcastsDownloader(client=c).download(url, tmp_path, **kw)


def test_can_handle_and_registry():
    d = ApplePodcastsDownloader()
    assert d.can_handle(URL) and is_supported_url(URL)
    assert not d.can_handle("https://example.com/podcasts.apple.com")
    reg = build_registry(Settings(_env_file=None, BOT_TOKEN="x"))
    names = [c.name for c in reg.candidates(URL)]
    assert names.index("apple-podcasts") < names.index("yt-dlp")


async def test_no_episode_raises_no_fallback(tmp_path):
    with pytest.raises(NoFallbackDownloadError, match="单集链接"):
        await run(handler(), tmp_path, url="https://podcasts.apple.com/ca/podcast/x/id1581562566")


async def test_success(tmp_path):
    calls = []
    r = await run(handler(calls), tmp_path)
    assert r.title == "涨乐早点听" and r.author == "涨乐" and r.source == "apple-podcasts"
    assert r.source_url == URL and len(r.text) == 300
    it = r.items[0]
    assert it.kind == "audio" and it.duration == 185 and it.path.suffix == ".m4a"
    assert it.path.stat().st_size == 1000 and it.thumbnail and it.thumbnail.exists()
    assert "country=ca" in calls[0][1] and "limit=200" in calls[0][1]


async def test_artwork_failure_ignored(tmp_path):
    r = await run(handler(art_ok=False), tmp_path)
    assert r.items[0].thumbnail is None


async def test_not_found_raises_download_error(tmp_path):
    calls = []
    with pytest.raises(DownloadError) as ei:
        await run(handler(calls, results=[]), tmp_path)
    assert not isinstance(ei.value, NoFallbackDownloadError)
    assert sum("itunes" in u for _, u in calls) == 2  # retried without country


async def test_precheck_too_large(tmp_path):
    calls = []
    with pytest.raises(FileTooLargeError) as ei:
        await run(handler(calls, head_len=5000), tmp_path, max_file_bytes=2000)
    assert ei.value.is_estimate
    assert not any(m == "GET" and "cdn" in u for m, u in calls)


async def test_actual_too_large(tmp_path):
    with pytest.raises(FileTooLargeError):
        await run(handler(size=3000, head_len=1), tmp_path, max_file_bytes=2000)
    assert not list(tmp_path.glob("*.m4a"))


def mk_result(tmp_path, thumb=True):
    a = tmp_path / "a.m4a"
    a.write_bytes(b"aaa")
    t = tmp_path / "t.jpg"
    t.write_bytes(b"j")
    it = MediaItem(path=a, duration=185, thumbnail=t if thumb else None, kind="audio")
    return MediaResult(items=[it], title="标题", author="节目", text="x" * 201, source_url=URL), it


def test_rich_audio_serializes_attach(tmp_path):
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.methods import SendRichMessage
    r, it = mk_result(tmp_path)
    rm = build_rich_audio_message(r, it)
    files = {}
    data = AiohttpSession().prepare_value(rm, bot=MagicMock(), files=files, _dumps_json=False)
    assert len(files) == 2 and str(data).count("attach://") == 2
    SendRichMessage(chat_id=1, rich_message=rm)
    kinds = [type(b).__name__ for b in rm.blocks]
    assert kinds[0] == "InputRichBlockAudio" and "InputRichBlockExpandableBlockQuotation" in kinds


def mkbot():
    bot = MagicMock()
    for n in ("send_audio", "send_rich_message", "send_message"):
        setattr(bot, n, AsyncMock())
    return bot


def job():
    return Job(id="j", chat_id=1, reply_to=5, url=URL, message_thread_id=None) if "message_thread_id" in Job.__dataclass_fields__ else Job(id="j", chat_id=1, reply_to=5, url=URL)


async def test_uploader_single_rich(tmp_path):
    bot = mkbot()
    r, _ = mk_result(tmp_path)
    await make_uploader(bot)(job(), r)
    bot.send_rich_message.assert_awaited_once()
    bot.send_audio.assert_not_called()


async def test_rich_failure_falls_back_to_send_audio(tmp_path):
    bot = mkbot()
    bot.send_rich_message.side_effect = [RuntimeError("nope"), None]
    r, it = mk_result(tmp_path)
    await send_audio_result(bot, job(), r, it)
    kw = bot.send_audio.call_args.kwargs
    assert kw["title"] == "标题" and kw["performer"] == "节目" and kw["duration"] == 185
    assert kw["reply_parameters"].message_id == 5 and kw["thumbnail"] is not None
    assert bot.send_rich_message.await_count == 2  # separate body text
