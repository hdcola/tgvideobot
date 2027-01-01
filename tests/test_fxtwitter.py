from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from aiogram.types import (
    FSInputFile,
    InputRichBlockCollage,
    InputRichBlockBlockQuotation,
    InputRichBlockExpandableBlockQuotation,
    InputRichBlockPhoto,
    InputRichMessage,
)

from tgvideobot.bot import build_rich_photo_message, build_text_html, make_uploader
from tgvideobot.config import Settings
from tgvideobot.downloaders import FxTwitterDownloader, YtDlpDownloader, build_registry
from tgvideobot.downloaders.fxtwitter import parse_status_url
from tgvideobot.models import DownloadError, FileTooLargeError, MediaItem, MediaResult
from tgvideobot.pipeline import Job

URL = "https://x.com/paluyyds/status/2135210453387362517?a=x&s=19"
AUTHOR = {"name": "王帕鲁", "screen_name": "paluyyds", "url": "https://x.com/paluyyds"}


def tweet(media, text="hello <world>"):
    return {"code": 200, "tweet": {"url": "https://x.com/paluyyds/status/2135210453387362517",
                                   "text": text, "author": AUTHOR, "media": media}}


def photos(n):
    return {"photos": [{"type": "photo", "url": f"https://pbs.twimg.com/media/{i}.jpg?name=orig",
                        "width": 10, "height": 20} for i in range(n)]}


def handler_for(payload, body=b"bytes", status=200, calls=None):
    def h(req: httpx.Request):
        if calls is not None:
            calls.append(str(req.url))
        if req.url.host == "api.fxtwitter.com":
            assert req.url.path == "/paluyyds/status/2135210453387362517"
            return httpx.Response(status, json=payload)
        return httpx.Response(200, content=body)
    return h


async def run(handler, tmp_path, **kw):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        return await FxTwitterDownloader(client=c).download(URL, tmp_path, **kw)


def test_can_handle():
    d = FxTwitterDownloader()
    for u in ["https://x.com/a/status/1", "https://twitter.com/a/status/1",
              "https://mobile.twitter.com/a/status/1", "https://x.com/i/status/1"]:
        assert d.can_handle(u)
    assert not d.can_handle("https://x.com/a")
    assert not d.can_handle("https://youtube.com/a/status/1")
    assert parse_status_url("https://x.com/i/status/9") == ("i", "9")


async def test_video(tmp_path):
    p = tweet({"videos": [{"url": "https://video.twimg.com/v.mp4", "width": 1, "height": 2, "duration": 3.5}]})
    r = await run(handler_for(p, body=b"vid"), tmp_path)
    assert r.source == "fxtwitter" and len(r.items) == 1
    it = r.items[0]
    assert it.kind == "video" and it.path.read_bytes() == b"vid" and it.duration == 3.5


async def test_six_photos(tmp_path):
    r = await run(handler_for(tweet(photos(6))), tmp_path)
    assert [i.kind for i in r.items] == ["photo"] * 6
    assert [i.path.name for i in r.items][0].endswith("_01.jpg")
    assert all(i.path.exists() for i in r.items)
    assert r.text == "hello <world>" and "王帕鲁" in r.author
    assert r.source_url.endswith("/status/2135210453387362517")


async def test_text_only(tmp_path):
    r = await run(handler_for(tweet({})), tmp_path)
    assert r.items == [] and r.text


async def test_nothing_raises(tmp_path):
    with pytest.raises(DownloadError):
        await run(handler_for(tweet({}, text="")), tmp_path)


async def test_http_error(tmp_path):
    with pytest.raises(DownloadError):
        await run(handler_for({}, status=404), tmp_path)


async def test_too_large_estimate_and_actual(tmp_path):
    p = tweet(photos(1))
    def h(req):
        if req.url.host == "api.fxtwitter.com":
            return httpx.Response(200, json=p)
        return httpx.Response(200, content=b"x" * 100)
    with pytest.raises(FileTooLargeError):
        await run(h, tmp_path, max_file_bytes=10)
    assert not list(tmp_path.glob("*.jpg"))


async def test_registry_order_and_fallback():
    reg = build_registry(Settings(BOT_TOKEN="t"))
    names = [type(d) for d in reg.candidates(URL)]
    assert names.index(FxTwitterDownloader) < names.index(YtDlpDownloader)
    assert FxTwitterDownloader not in [type(d) for d in reg.candidates("https://youtube.com/watch?v=1")]


# ---- bot side ----
def mkbot():
    bot = MagicMock()
    for n in ("send_video", "send_photo", "send_media_group", "send_rich_message", "send_message"):
        setattr(bot, n, AsyncMock())
    return bot


def res(tmp_path, n, text="body"):
    items = []
    for i in range(n):
        f = tmp_path / f"{i}.jpg"
        f.write_bytes(b"x")
        items.append(MediaItem(path=f, kind="photo"))
    return MediaResult(items=items, text=text, author="A", author_url="https://x.com/a",
                       source_url="https://x.com/a/status/1")


def job():
    return Job(url="u", chat_id=5, reply_to=7, message_thread_id=3)


async def test_single_photo(tmp_path):
    bot = mkbot()
    bot.send_rich_message.side_effect = RuntimeError("no")
    await make_uploader(bot)(job(), res(tmp_path, 1))
    bot.send_photo.assert_awaited_once()
    kw = bot.send_photo.call_args.kwargs
    assert kw["reply_to_message_id"] == 7 and kw["message_thread_id"] == 3
    bot.send_media_group.assert_not_called()


async def test_album_batches_of_ten(tmp_path):
    bot = mkbot()
    bot.send_rich_message.side_effect = RuntimeError("no")  # force fallback
    await make_uploader(bot)(job(), res(tmp_path, 23))
    sizes = [len(c.kwargs["media"]) for c in bot.send_media_group.call_args_list]
    assert sizes == [10, 10, 3]
    assert all(c.kwargs["message_thread_id"] == 3 and c.kwargs["reply_to_message_id"] == 7
               for c in bot.send_media_group.call_args_list)
    bot.send_photo.assert_not_called()


async def test_remainder_of_one_uses_send_photo(tmp_path):
    bot = mkbot()
    bot.send_rich_message.side_effect = RuntimeError("no")  # force fallback
    await make_uploader(bot)(job(), res(tmp_path, 11))
    assert bot.send_media_group.await_count == 1 and bot.send_photo.await_count == 1


async def test_rich_message_text(tmp_path):
    bot = mkbot()
    await make_uploader(bot)(job(), res(tmp_path, 0, text="a<b"))
    kw = bot.send_rich_message.call_args.kwargs
    h = kw["rich_message"].html
    assert "<blockquote>a&lt;b</blockquote>" in h and "https://x.com/a/status/1" in h
    assert kw["reply_parameters"].message_id == 7 and kw["message_thread_id"] == 3
    bot.send_message.assert_not_called()


async def test_rich_fallback_to_html(tmp_path):
    bot = mkbot()
    bot.send_rich_message.side_effect = RuntimeError("method not found")
    await make_uploader(bot)(job(), res(tmp_path, 0, text="x" * 300))
    kw = bot.send_message.call_args.kwargs
    assert kw["parse_mode"] == "HTML" and "<blockquote expandable>" in kw["text"]
    assert kw["message_thread_id"] == 3


async def test_video_without_text_keeps_caption(tmp_path):
    bot = mkbot()
    f = tmp_path / "v.mp4"
    f.write_bytes(b"x")
    r = MediaResult(items=[MediaItem(path=f)], title="T")
    await make_uploader(bot)(job(), r)
    assert bot.send_video.call_args.kwargs["caption"] == "T"
    bot.send_rich_message.assert_not_called()


def test_long_text_truncated():
    r = MediaResult(text="x" * 10000, author="A", source_url="https://x.com/a/status/1")
    assert len(build_text_html(r)) <= 4096


async def test_single_photo_combined_rich(tmp_path):
    bot = mkbot()
    await make_uploader(bot)(job(), res(tmp_path, 1, text="hi"))
    bot.send_rich_message.assert_awaited_once()
    kw = bot.send_rich_message.call_args.kwargs
    rm = kw["rich_message"]
    assert isinstance(rm, InputRichMessage) and rm.html is None
    assert isinstance(rm.blocks[0], InputRichBlockPhoto)
    assert isinstance(rm.blocks[0].photo.media, FSInputFile) and rm.media is None
    assert any(isinstance(b, InputRichBlockBlockQuotation) for b in rm.blocks)
    assert kw["reply_parameters"].message_id == 7 and kw["message_thread_id"] == 3
    bot.send_photo.assert_not_called()
    bot.send_media_group.assert_not_called()
    bot.send_message.assert_not_called()


async def test_six_photos_combined_collage(tmp_path):
    bot = mkbot()
    await make_uploader(bot)(job(), res(tmp_path, 6, text="hi"))
    bot.send_rich_message.assert_awaited_once()
    rm = bot.send_rich_message.call_args.kwargs["rich_message"]
    col = rm.blocks[0]
    assert isinstance(col, InputRichBlockCollage) and len(col.blocks) == 6
    assert all(isinstance(b, InputRichBlockPhoto) for b in col.blocks)
    assert all(isinstance(b.photo.media, FSInputFile) for b in col.blocks) and rm.media is None
    assert any(isinstance(b, InputRichBlockBlockQuotation) for b in rm.blocks)
    bot.send_media_group.assert_not_called()


async def test_combined_failure_falls_back(tmp_path):
    bot = mkbot()
    bot.send_rich_message.side_effect = [RuntimeError("rejected"), None]
    await make_uploader(bot)(job(), res(tmp_path, 6, text="hi"))
    bot.send_media_group.assert_awaited_once()
    assert len(bot.send_media_group.call_args.kwargs["media"]) == 6
    assert bot.send_rich_message.await_count == 2
    assert bot.send_rich_message.call_args.kwargs["rich_message"].html is not None


async def test_combined_message_serializes(tmp_path):
    from aiogram.methods import SendRichMessage
    from aiogram.client.session.aiohttp import AiohttpSession
    rm = build_rich_photo_message(res(tmp_path, 3), res(tmp_path, 3).items)
    files = {}
    data = AiohttpSession().prepare_value(rm, bot=MagicMock(), files=files, _dumps_json=False)
    assert len(files) == 3
    assert "tg://photo" not in str(data) and str(data).count("attach://") == 3
    SendRichMessage(chat_id=1, rich_message=rm)


async def test_html_short_expanded_long_collapsed(tmp_path):
    for n, tag in ((200, "<blockquote>"), (201, "<blockquote expandable>")):
        bot = mkbot()
        await make_uploader(bot)(job(), res(tmp_path, 0, text="x" * n))
        assert tag in bot.send_rich_message.call_args.kwargs["rich_message"].html


async def test_blocks_short_expanded_long_collapsed(tmp_path):
    for n, cls in ((200, InputRichBlockBlockQuotation), (201, InputRichBlockExpandableBlockQuotation)):
        bot = mkbot()
        await make_uploader(bot)(job(), res(tmp_path, 1, text="x" * n))
        rm = bot.send_rich_message.call_args.kwargs["rich_message"]
        assert any(type(b) is cls for b in rm.blocks)


# ---- X Article (Draft.js) ----

def _blk(t, text="", ents=()):
    return {"type": t, "text": text, "entityRanges": [{"key": k, "offset": 0, "length": 1} for k in ents]}


def _article_payload(blocks, entity_map, medias=(), cover=None):
    return {"code": 200, "tweet": {
        "url": "https://x.com/paluyyds/status/2135210453387362517",
        "text": "https://x.com/i/article/1", "author": AUTHOR,
        "article": {"id": "1", "title": "The Title", "cover_media": cover or {},
                    "content": {"blocks": blocks, "entityMap": entity_map},
                    "media_entities": [{"media_id": m, "media_info": {
                        "original_img_url": f"https://pbs.twimg.com/media/{m}.jpg",
                        "original_img_width": 5, "original_img_height": 6}} for m in medias]}}}


def _entities_list():
    return [
        {"key": "0", "value": {"type": "MEDIA", "data": {"mediaItems": [{"mediaId": "m1"}]}}},
        {"key": "1", "value": {"type": "MARKDOWN", "data": {"markdown": "| a | b |"}}},
        {"key": "2", "value": {"type": "DIVIDER", "data": {}}},
    ]


def _article_blocks():
    return [
        _blk("header-one", "H1"), _blk("unstyled", "para"), _blk("blockquote", "quote"),
        _blk("unstyled", "  "), _blk("code-block", "x = 1"),
        _blk("unordered-list-item", "bullet"),
        _blk("ordered-list-item", "one"), _blk("ordered-list-item", "two"),
        _blk("unstyled", "mid"), _blk("ordered-list-item", "again"),
        _blk("atomic", " ", [0]), _blk("atomic", " ", [1]), _blk("atomic", " ", [2]),
        _blk("header-two", "H2"),
    ]


@pytest.mark.parametrize("as_dict", [False, True])
async def test_article_blocks(tmp_path, as_dict):
    em = _entities_list()
    if as_dict:
        em = {e["key"]: e["value"] for e in em}
    payload = _article_payload(_article_blocks(), em, medias=["m1"])
    r = await run(handler_for(payload), tmp_path)
    assert r.title == "The Title"
    assert r.source == "fxtwitter"
    assert [(b.kind, b.text) for b in r.blocks if b.kind != "photo"] == [
        ("heading", "H1"), ("paragraph", "para"), ("paragraph", "quote"), ("paragraph", "x = 1"),
        ("paragraph", "• bullet"), ("paragraph", "1. one"), ("paragraph", "2. two"),
        ("paragraph", "mid"), ("paragraph", "1. again"),
        ("paragraph", "| a | b |"), ("divider", None), ("heading", "H2"),
    ]
    kinds = [b.kind for b in r.blocks]
    assert kinds.index("photo") == 9  # right after "1. again"
    assert len(r.items) == 1 and r.items[0].path.exists()
    assert "para" in r.text and "https://x.com/i/article" not in r.text


async def test_article_cover_and_image_failure(tmp_path):
    cover = {"media_info": {"original_img_url": "https://pbs.twimg.com/media/cover.jpg"}}
    payload = _article_payload([_blk("unstyled", "t"), _blk("atomic", " ", [0])],
                               _entities_list(), medias=["m1"], cover=cover)

    def h(req):
        if req.url.host == "api.fxtwitter.com":
            return httpx.Response(200, json=payload)
        if "m1" in req.url.path:
            return httpx.Response(404)
        return httpx.Response(200, content=b"x")

    r = await run(h, tmp_path)
    assert [b.kind for b in r.blocks] == ["photo", "paragraph"]
    assert len(r.items) == 1


async def test_article_truncation(tmp_path):
    from tgvideobot.downloaders.fxtwitter import MAX_TOTAL_ARTICLE_CHARS, TRUNCATION_NOTICE
    blocks = [_blk("unstyled", "p" * 1000) for _ in range(100)]
    r = await run(handler_for(_article_payload(blocks, [])), tmp_path)
    assert r.blocks[-1].text == TRUNCATION_NOTICE
    assert sum(len(b.text) for b in r.blocks) <= MAX_TOTAL_ARTICLE_CHARS
    assert len(r.blocks) == 90


async def test_article_ordered_message_and_normal_tweet_unchanged(tmp_path):
    from aiogram.types import InputRichBlockDetails
    from tgvideobot.bot import build_ordered_rich_message
    blocks = [_blk("unstyled", "q" * 400) for _ in range(5)]
    r = await run(handler_for(_article_payload(blocks, [])), tmp_path)
    msg = build_ordered_rich_message(r)
    assert any(isinstance(b, InputRichBlockDetails) for b in msg.blocks)
    plain = await run(handler_for(tweet(photos(2))), tmp_path)
    assert plain.blocks == [] and len(plain.items) == 2


# ---- tables / dividers ----

def test_parse_markdown_segments():
    from tgvideobot.downloaders.fxtwitter import parse_markdown_segments as p
    md = "| 核心指标 | 2027 年基准判断 |\n| :---: | --- |\n| A | 1 |\n| B |"
    assert p(md) == [("table", [["核心指标", "2027 年基准判断"], ["A", "1"], ["B", ""]])]
    assert p("a | b\n--- | ---\nx | y") == [("table", [["a", "b"], ["x", "y"]])]
    assert p("前文\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n后文") == [
        ("text", "前文"), ("table", [["a", "b"], ["1", "2"]]), ("text", "后文")]
    assert p("**bold** text\n- item") == [("text", "**bold** text\n- item")]
    assert p("| a | b |") == [("text", "| a | b |")]


async def test_article_table_and_divider_blocks(tmp_path):
    from tgvideobot.bot import build_ordered_rich_message
    from aiogram.types import InputRichBlockDivider, InputRichBlockTable
    md = "前文\n| h1 | h2 |\n| :---: | --- |\n| a | b |\n后文"
    em = [{"key": "0", "value": {"type": "MARKDOWN", "data": {"markdown": md}}},
          {"key": "1", "value": {"type": "DIVIDER", "data": {}}},
          {"key": "2", "value": {"type": "MARKDOWN", "data": {"markdown": "plain **md**"}}}]
    r = await run(handler_for(_article_payload([_blk("atomic", " ", [0]), _blk("atomic", " ", [1]),
                                                _blk("atomic", " ", [2])], em)), tmp_path)
    assert [b.kind for b in r.blocks] == ["paragraph", "table", "paragraph", "divider", "paragraph"]
    assert r.blocks[1].rows == [["h1", "h2"], ["a", "b"]]
    assert "h1 | h2" in r.text and "———" in r.text
    msg = build_ordered_rich_message(r, collapse=False)
    tbl = next(b for b in msg.blocks if isinstance(b, InputRichBlockTable))
    assert any(isinstance(b, InputRichBlockDivider) for b in msg.blocks)
    d = tbl.model_dump(exclude_none=True)
    assert d["type"] == "table" and d["is_bordered"] and d["is_striped"] and d["is_compact"]
    assert [[c["is_header"] for c in row] for row in d["cells"]] == [[True, True], [False, False]]
    assert d["cells"][1][0]["text"] == "a" and d["cells"][0][0]["align"] == "left"


async def test_article_table_truncation(tmp_path):
    big = "| a | b |\n| - | - |\n" + "\n".join(f"| {'x'*50} | {i} |" for i in range(2000))
    em = [{"key": "0", "value": {"type": "MARKDOWN", "data": {"markdown": big}}}]
    r = await run(handler_for(_article_payload([_blk("unstyled", "p"), _blk("atomic", " ", [0])], em)), tmp_path)
    assert [b.kind for b in r.blocks] == ["paragraph", "paragraph"]  # table dropped + notice


async def test_long_x_article_single_message_with_late_photo(tmp_path):
    """~6.3k chars + an image after char 3500 stays in ONE RichMessage."""
    from tgvideobot.bot import build_ordered_rich_messages
    blocks = [_blk("unstyled", "z" * 900) for _ in range(7)]
    r = await run(handler_for(_article_payload(blocks, [])), tmp_path)
    assert sum(len(b.text or "") for b in r.blocks) > 6000
    assert len(build_ordered_rich_messages(r)) == 1


S1 = r"10YE=\sum_i MV_i\times\frac{D_i}{D_{10}}"
S2 = r"DV01=MV\times D_{\mathrm{mod}}\times0.0001"


@pytest.mark.asyncio
async def test_article_consecutive_bracket_math(tmp_path):
    from tgvideobot.bot import build_ordered_rich_message
    from aiogram.types import InputRichBlockMathematicalExpression as M
    text = rf"\[ {S1} \]\[ {S2} \]"
    r = await run(handler_for(_article_payload([_blk("unstyled", text)], [])), tmp_path)
    assert [(b.kind, b.text) for b in r.blocks] == [("math", S1), ("math", S2)]
    msg = build_ordered_rich_message(r, collapse=False)
    maths = [b for b in msg.blocks if isinstance(b, M)]
    assert [m.expression for m in maths] == [S1, S2]
    assert maths[0].model_dump(exclude_none=True) == {"type": "mathematical_expression", "expression": S1}


@pytest.mark.asyncio
async def test_article_dollar_math_multiline_mixed(tmp_path):
    md = "前文\n$$\na=b\n+c\n$$\n中间 \\[ x^2 \\] 后文"
    em = [{"key": "0", "value": {"type": "MARKDOWN", "data": {"markdown": md}}}]
    r = await run(handler_for(_article_payload([_blk("atomic", " ", [0])], em)), tmp_path)
    assert [(b.kind, b.text) for b in r.blocks] == [
        ("paragraph", "前文"), ("math", "a=b\n+c"), ("paragraph", "中间"), ("math", "x^2"), ("paragraph", "后文")]
    assert "a=b" in r.text


@pytest.mark.asyncio
async def test_article_plain_text_no_math(tmp_path):
    r = await run(handler_for(_article_payload([_blk("unstyled", "cost $5 and $6")], [])), tmp_path)
    assert [(b.kind, b.text) for b in r.blocks] == [("paragraph", "cost $5 and $6")]


@pytest.mark.parametrize("n,expected", [(11, [10, 1]), (12, [10, 2])])
async def test_many_photos_single_rich_message(tmp_path, n, expected):
    bot = mkbot()
    await make_uploader(bot)(job(), res(tmp_path, n, text="hi"))
    bot.send_rich_message.assert_awaited_once()
    rm = bot.send_rich_message.call_args.kwargs["rich_message"]
    media = rm.blocks[: len(expected)]
    for blk, cnt in zip(media, expected):
        if cnt == 1:
            assert isinstance(blk, InputRichBlockPhoto)
        else:
            assert isinstance(blk, InputRichBlockCollage) and len(blk.blocks) == cnt
    assert not any(isinstance(b, (InputRichBlockCollage, InputRichBlockPhoto)) for b in rm.blocks[len(expected):])
    assert any(isinstance(b, InputRichBlockBlockQuotation) for b in rm.blocks)
    bot.send_media_group.assert_not_called()
    bot.send_message.assert_not_called()


async def test_many_photos_rich_failure_falls_back_to_batches(tmp_path):
    bot = mkbot()
    bot.send_rich_message.side_effect = [RuntimeError("too many media"), None]
    await make_uploader(bot)(job(), res(tmp_path, 12, text="hi"))
    sizes = [len(c.kwargs["media"]) for c in bot.send_media_group.call_args_list]
    assert sizes == [10, 2]
    assert bot.send_rich_message.await_count == 2


# ---- video + text combined rich message ----
def vres(tmp_path, n=1, text="short", **kw):
    items = []
    for i in range(n):
        f = tmp_path / f"v{i}.mp4"
        f.write_bytes(b"x")
        t = tmp_path / f"t{i}.jpg"
        t.write_bytes(b"x")
        items.append(MediaItem(path=f, width=10, height=20, duration=3.5, thumbnail=t))
    return MediaResult(items=items, text=text, author="A", author_url="https://x.com/a",
                       source_url="https://x.com/a/status/1", **kw)


@pytest.mark.parametrize("n,quote", [(50, InputRichBlockBlockQuotation), (300, InputRichBlockExpandableBlockQuotation)])
async def test_video_with_text_single_rich(tmp_path, n, quote):
    from aiogram.types import InputRichBlockVideo
    bot = mkbot()
    await make_uploader(bot)(job(), vres(tmp_path, 1, text="x" * n))
    bot.send_video.assert_not_called()
    bot.send_rich_message.assert_awaited_once()
    kw = bot.send_rich_message.call_args.kwargs
    assert kw["reply_parameters"].message_id == 7 and kw["message_thread_id"] == 3
    blocks = kw["rich_message"].blocks
    assert isinstance(blocks[0], InputRichBlockVideo)
    assert any(isinstance(b, quote) for b in blocks)
    assert "🔗 原帖" in str(blocks[-1])


async def test_video_rich_message_serializes(tmp_path):
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.types import InputRichBlockVideo
    r = vres(tmp_path, 2)
    rm = build_rich_photo_message(r, [], videos=r.items)
    assert sum(isinstance(b, InputRichBlockVideo) for b in rm.blocks) == 2
    files = {}
    data = AiohttpSession().prepare_value(rm, bot=MagicMock(), files=files, _dumps_json=False)
    assert len(files) == 4  # 2 videos + 2 thumbnails
    assert str(data).count("attach://") == 4


async def test_video_rich_failure_falls_back(tmp_path):
    bot = mkbot()
    bot.send_rich_message.side_effect = [RuntimeError("too big"), None]
    await make_uploader(bot)(job(), vres(tmp_path, 1, text="hi"))
    bot.send_video.assert_awaited_once()
    assert bot.send_video.call_args.kwargs["caption"] is None
    assert bot.send_rich_message.await_count == 2  # combined attempt + standalone body


async def test_plain_video_skips_rich(tmp_path):
    bot = mkbot()
    r = vres(tmp_path, 1, text=None)
    r.author = r.author_url = r.source_url = None
    await make_uploader(bot)(job(), r)
    bot.send_video.assert_awaited_once()
    bot.send_rich_message.assert_not_called()


# ---- video compatibility / thumbnail ----
from tgvideobot.downloaders import fxtwitter as fxmod

U1080 = "https://video.twimg.com/v/vid/avc1/1920x1080/a.mp4?tag=29"
U720 = "https://video.twimg.com/v/vid/avc1/1280x720/b.mp4?tag=29"
U360 = "https://video.twimg.com/v/vid/avc1/640x360/c.mp4?tag=29"
THUMB = "https://pbs.twimg.com/amplify_video_thumb/1/img/t.jpg"


def vid_payload(formats, thumb=THUMB):
    v = {"url": U1080, "width": 1920, "height": 1080, "duration": 3.0, "formats": formats}
    if thumb:
        v["thumbnail_url"] = thumb
    return tweet({"videos": [v]})


def fmts(*urls_rates):
    return [{"url": u, "bitrate": b, "container": "mp4", "codec": "h264"} for u, b in urls_rates]


def fake_probe(levels):
    """levels: {url-substring-in-file-content: level}; the mock server returns the URL as body."""
    async def probe(path):
        body = path.read_bytes().decode()
        lvl = next(l for k, l in levels.items() if k in body)
        return {"compatible": lvl <= 41, "codec": "h264", "pix_fmt": "yuv420p", "level": lvl, "profile": "High"}
    return probe


def url_body_handler(payload, calls):
    def h(req: httpx.Request):
        calls.append(str(req.url))
        if req.url.host == "api.fxtwitter.com":
            return httpx.Response(200, json=payload)
        return httpx.Response(200, content=str(req.url).encode())
    return h


async def test_thumbnail_downloaded(tmp_path, monkeypatch):
    monkeypatch.setattr(fxmod, "_probe_video_compat", AsyncMock(return_value=None))
    r = await run(handler_for(vid_payload([]), body=b"jpgdata"), tmp_path)
    assert r.items[0].thumbnail and r.items[0].thumbnail.read_bytes() == b"jpgdata"


async def test_thumbnail_failure_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(fxmod, "_probe_video_compat", AsyncMock(return_value=None))

    def h(req):
        if req.url.host == "api.fxtwitter.com":
            return httpx.Response(200, json=vid_payload([]))
        if "thumb" in req.url.path:
            return httpx.Response(404)
        return httpx.Response(200, content=b"vid")
    r = await run(h, tmp_path)
    assert r.items[0].thumbnail is None and r.items[0].path.read_bytes() == b"vid"


async def test_incompatible_level_uses_720_variant(tmp_path, monkeypatch):
    monkeypatch.setattr(fxmod, "_probe_video_compat", fake_probe({"1920x1080": 50, "1280x720": 40}))
    tc = AsyncMock()
    monkeypatch.setattr(fxmod, "_transcode_compat", tc)
    calls = []
    r = await run(url_body_handler(vid_payload(fmts((U360, 832000), (U720, 2176000), (U1080, 10368000))), calls), tmp_path)
    it = r.items[0]
    assert b"1280x720" in it.path.read_bytes() and (it.width, it.height) == (1280, 720)
    assert not any("640x360" in c for c in calls)
    tc.assert_not_called()
    assert not list(tmp_path.glob("*.alt.mp4"))


async def test_no_compatible_variant_triggers_transcode(tmp_path, monkeypatch):
    monkeypatch.setattr(fxmod, "_probe_video_compat", fake_probe({"1920x1080": 50}))

    async def tc(src, dst):
        dst.write_bytes(b"transcoded")
        return True
    monkeypatch.setattr(fxmod, "_transcode_compat", tc)
    r = await run(url_body_handler(vid_payload(fmts((U1080, 10368000))), []), tmp_path)
    assert r.items[0].path.read_bytes() == b"transcoded"
    assert not list(tmp_path.glob("*.tc.mp4"))


async def test_transcode_failure_keeps_original(tmp_path, monkeypatch):
    monkeypatch.setattr(fxmod, "_probe_video_compat", fake_probe({"1920x1080": 50}))
    monkeypatch.setattr(fxmod, "_transcode_compat", AsyncMock(return_value=False))
    r = await run(url_body_handler(vid_payload([]), []), tmp_path)
    assert b"1920x1080" in r.items[0].path.read_bytes()


async def test_transcode_too_large_keeps_original(tmp_path, monkeypatch):
    monkeypatch.setattr(fxmod, "_probe_video_compat", fake_probe({"1920x1080": 50}))

    async def tc(src, dst):
        dst.write_bytes(b"x" * 10000)
        return True
    monkeypatch.setattr(fxmod, "_transcode_compat", tc)
    r = await run(url_body_handler(vid_payload([]), []), tmp_path, max_file_bytes=5000)
    assert b"1920x1080" in r.items[0].path.read_bytes()
    assert not list(tmp_path.glob("*.tc.mp4"))


def test_ffmpeg_cmd_args(tmp_path):
    cmd = fxmod._ffmpeg_compat_cmd("ffmpeg", tmp_path / "in.mp4", tmp_path / "out.mp4")
    s = " ".join(cmd)
    for frag in ["-c:v libx264", "-profile:v high", "-level 4.1", "-pix_fmt yuv420p",
                 "-preset fast", "-crf 23", "-c:a aac", "-movflags +faststart"]:
        assert frag in s
    assert cmd[-1].endswith("out.mp4") and cmd[:3] == ["ffmpeg", "-y", "-i"]


async def test_compatible_no_transcode_no_redownload(tmp_path, monkeypatch):
    probe = AsyncMock(return_value={"compatible": True, "codec": "h264", "pix_fmt": "yuv420p", "level": 40, "profile": "High"})
    monkeypatch.setattr(fxmod, "_probe_video_compat", probe)
    tc = AsyncMock()
    monkeypatch.setattr(fxmod, "_transcode_compat", tc)
    calls = []
    r = await run(url_body_handler(vid_payload(fmts((U720, 2176000), (U1080, 10368000))), calls), tmp_path)
    assert b"1920x1080" in r.items[0].path.read_bytes() and r.items[0].width == 1920
    tc.assert_not_called()
    assert probe.await_count == 1
    assert sum("video.twimg.com" in c and c.endswith(".mp4?tag=29") for c in calls) == 1


async def test_probe_skipped_without_ffprobe(tmp_path, monkeypatch):
    monkeypatch.setattr(fxmod.shutil, "which", lambda _n: None)
    assert await fxmod._probe_video_compat(tmp_path / "x.mp4") is None


def test_alt_urls_from_variants_sorted_and_excluded():
    v = {"variants": [{"url": "a", "bitrate": 1, "content_type": "video/mp4"},
                      {"url": "m", "bitrate": 0, "content_type": "application/x-mpegURL"},
                      {"url": "b", "bitrate": 5, "content_type": "video/mp4"},
                      {"url": "c", "bitrate": 9, "content_type": "video/mp4"}]}
    assert fxmod._alt_mp4_urls(v, {"c"}) == ["b", "a"]
