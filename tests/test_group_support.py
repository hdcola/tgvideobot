from unittest.mock import AsyncMock, MagicMock

import pytest

from tgvideobot.bot import handle_message, make_error_notifier, make_uploader
from tgvideobot.config import Settings
from tgvideobot.models import MediaItem, MediaResult
from tgvideobot.pipeline import Job
from tgvideobot.urls import is_supported_url


def mk(monkeypatch, **env):
    for k in list(__import__("os").environ):
        if k in Settings.model_fields:
            monkeypatch.delenv(k)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return Settings(_env_file=None)


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/watch?v=1", "https://m.youtube.com/x", "https://youtu.be/a",
    "https://v.douyin.com/abc/", "https://x.com/a/status/1", "https://t.co/xyz",
    "http://xhslink.com/a", "https://www.xiaohongshu.com/explore/1", "https://www.rednote.com/a",
    "https://www.facebook.com/share/v/abc/", "https://fb.watch/abc/", "https://m.facebook.com/watch/?v=1",
    "https://www.instagram.com/reel/abc/", "https://instagr.am/p/abc/",
])
def test_supported(url):
    assert is_supported_url(url)


@pytest.mark.parametrize("url", [
    "https://notyoutube.com/x", "https://youtube.com.evil.io/x", "https://example.com",
    "https://fakex.com/a", "not a url", "https://notfacebook.com/a", "https://facebook.com.evil.io/a",
    "https://notinstagram.com/reel/a",
])
def test_unsupported(url):
    assert not is_supported_url(url)


def test_extra_domains():
    assert not is_supported_url("https://www.bilibili.com/v")
    assert is_supported_url("https://www.bilibili.com/v", extra_domains=["bilibili.com"])


def test_chat_ids_parse_and_or(monkeypatch):
    s = mk(monkeypatch, ALLOWED_CHAT_IDS="-1001234567890, 5")
    assert s.ALLOWED_CHAT_IDS == [-1001234567890, 5]
    assert s.is_allowed(1, -1001234567890)
    assert not s.is_allowed(1, -42)
    s = mk(monkeypatch, ALLOWED_CHAT_IDS="[-100]", ALLOWED_USER_IDS="7")
    assert s.is_allowed(7, -1) and s.is_allowed(8, -100) and not s.is_allowed(8, -1)
    assert mk(monkeypatch).is_allowed(1, -1)
    assert mk(monkeypatch, EXTRA_SUPPORTED_DOMAINS="a.com, b.org").EXTRA_SUPPORTED_DOMAINS == ["a.com", "b.org"]


def msg(text=None, caption=None, is_bot=False, chat_id=-100, thread=None, user_id=1):
    m = MagicMock()
    m.text, m.caption = text, caption
    m.from_user = MagicMock(id=user_id, is_bot=is_bot)
    m.chat.id = chat_id
    m.message_id = 11
    m.message_thread_id = thread
    m.reply = AsyncMock(return_value=MagicMock(message_id=12))
    return m


def pl():
    p = MagicMock()
    return p


async def test_text_supported_enqueued(monkeypatch):
    p = pl()
    m = msg(text="hi https://youtu.be/abc", thread=99)
    await handle_message(m, mk(monkeypatch), lambda: p)
    job = p.submit.call_args.args[0]
    assert job.url == "https://youtu.be/abc" and job.message_thread_id == 99
    assert job.status_message_id == 12 and job.chat_id == -100


async def test_caption_url(monkeypatch):
    p = pl()
    await handle_message(msg(caption="看 https://v.douyin.com/x/"), mk(monkeypatch), lambda: p)
    assert p.submit.call_args.args[0].url == "https://v.douyin.com/x/"


async def test_unsupported_silent(monkeypatch):
    p = pl()
    m = msg(text="https://example.com/a hello")
    await handle_message(m, mk(monkeypatch), lambda: p)
    p.submit.assert_not_called()
    m.reply.assert_not_called()


async def test_bot_ignored(monkeypatch):
    p = pl()
    m = msg(text="https://youtu.be/abc", is_bot=True)
    await handle_message(m, mk(monkeypatch), lambda: p)
    p.submit.assert_not_called()
    m.reply.assert_not_called()


async def test_not_allowed_silent(monkeypatch):
    p = pl()
    m = msg(text="https://youtu.be/abc")
    await handle_message(m, mk(monkeypatch, ALLOWED_CHAT_IDS="-555"), lambda: p)
    p.submit.assert_not_called()
    m.reply.assert_not_called()
    await handle_message(m, mk(monkeypatch, ALLOWED_CHAT_IDS="-555", ALLOWED_USER_IDS="1"), lambda: p)
    p.submit.assert_called_once()


async def test_thread_id_passthrough(tmp_path):
    bot = MagicMock()
    bot.send_video = AsyncMock()
    bot.send_message = AsyncMock()
    bot.edit_message_text = AsyncMock()
    f = tmp_path / "v.mp4"
    f.write_bytes(b"x")
    res = MediaResult(title="t", items=[MediaItem(path=f)])
    await make_uploader(bot)(Job(url="u", chat_id=1, message_thread_id=7), res)
    assert bot.send_video.call_args.kwargs["message_thread_id"] == 7
    await make_uploader(bot)(Job(url="u", chat_id=1), res)
    assert "message_thread_id" not in bot.send_video.call_args.kwargs
    # fallback error reply (no status message to edit)
    await make_error_notifier(bot)(Job(url="u", chat_id=1, message_thread_id=7), "boom")
    assert bot.send_message.call_args.kwargs["message_thread_id"] == 7
    await make_error_notifier(bot)(Job(url="u", chat_id=1), "boom")
    assert "message_thread_id" not in bot.send_message.call_args.kwargs
