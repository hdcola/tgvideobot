import asyncio

import httpx
import pytest

from aiogram.types import InputRichBlockCollage, InputRichBlockDetails, InputRichBlockParagraph, InputRichBlockPhoto, InputRichBlockSectionHeading

from tgvideobot.bot import (
    HTML_FALLBACK_TEXT_CHARS,
    build_ordered_rich_message,
    send_ordered_article,
    build_rich_photo_message,
    build_text_html,
)
from tgvideobot.config import Settings
from tgvideobot.downloaders import WechatArticleDownloader, build_registry
from tgvideobot.downloaders.wechat import MAX_TOTAL_ARTICLE_CHARS, USER_AGENT, is_wechat_url
from tgvideobot.models import ContentBlock, DownloadError, MediaItem, MediaResult

URL = "https://mp.weixin.qq.com/s/AbCdEf123"
IMG = "https://mmbiz.qpic.cn/mmbiz_jpg/abc{n}/640?wx_fmt=jpeg"


def page(imgs=0, body="<p>第一段</p><p>第二段 &amp; more</p>", og_image=None):
    tags = "".join(
        f'<p><img src="data:image/svg+xml,xx" data-src="{IMG.format(n=i)}"/></p>' for i in range(imgs)
    )
    og = f'<meta property="og:image" content="{og_image}"/>' if og_image else ""
    return f"""<html><head>
<meta property="og:title" content="测试 &amp; 标题 "/>{og}
<meta property="og:description" content="摘要"/>
<script>var nickname = "脚本号"; var msg_title = 'x';</script></head><body>
<h1 id="activity-name"> 备用标题 </h1>
<a id="js_name"> 测试公众号 </a>
<div id="js_content"><script>alert(1)</script><style>.a{{}}</style>{body}{tags}</div>
</body></html>"""


def mk_handler(html, calls=None, img_status=200):
    def h(req: httpx.Request):
        if calls is not None:
            calls.append(req)
        if req.url.host == "mp.weixin.qq.com":
            return httpx.Response(200, text=html)
        return httpx.Response(img_status, content=b"IMG", headers={"content-type": "image/jpeg"})
    return h


async def run(handler, tmp_path):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        return await WechatArticleDownloader(client=c).download(URL, tmp_path)


def test_can_handle():
    d = WechatArticleDownloader()
    assert d.can_handle(URL)
    assert d.can_handle("https://mp.weixin.qq.com/s?__biz=MzA&mid=1&idx=1&sn=ab#wechat_redirect")
    assert not d.can_handle("https://weixin.qq.com/s/x")
    assert not d.can_handle("https://evilmp.weixin.qq.com.example.com/s/x")
    assert is_wechat_url(URL)
    from tgvideobot.urls import is_supported_url
    assert is_supported_url(URL)


def test_registry_order():
    names = [d.name for d in build_registry(Settings(BOT_TOKEN="x")).candidates(URL)]
    assert names[0] == "wechat"
    assert names.index("wechat") < names.index("yt-dlp")


async def test_article_extraction(tmp_path):
    calls = []
    r = await run(mk_handler(page(imgs=2), calls), tmp_path)
    assert r.title == "测试 & 标题"
    assert r.author == "测试公众号"
    assert r.text == "第一段\n第二段 & more"
    assert "alert" not in r.text
    assert r.source == "wechat" and r.source_url == URL
    assert [i.kind for i in r.items] == ["photo", "photo"]
    assert all(i.path.exists() and i.path.suffix == ".jpg" for i in r.items)
    img_reqs = [c for c in calls if c.url.host == "mmbiz.qpic.cn"]
    assert len(img_reqs) == 2
    assert all(c.headers["referer"] == "https://mp.weixin.qq.com/" for c in img_reqs)
    assert all(c.headers["user-agent"] == USER_AGENT for c in calls)


async def test_fallback_title_author_and_og_image(tmp_path):
    html = """<html><head><meta name="author" content="元作者"/>
<meta property="og:image" content="https://mmbiz.qpic.cn/cover/0?wx_fmt=png"/></head>
<body><h1 id="activity-name">H1 标题</h1><div id="js_content"><p>正文</p></div></body></html>"""
    r = await run(mk_handler(html), tmp_path)
    assert r.title == "H1 标题"
    assert r.author == "元作者"
    assert r.text == "正文"
    assert len(r.items) == 1 and r.items[0].path.suffix == ".png"


async def test_script_var_title_and_nickname(tmp_path):
    html = """<html><body><script>var msg_title = 'JS 标题'; var nickname = "JS 号";</script>
<div id="js_content"><p>x</p></div></body></html>"""
    r = await run(mk_handler(html), tmp_path)
    assert (r.title, r.author) == ("JS 标题", "JS 号")


async def test_js_template_body_decodes_hex_escapes_and_strips_tags(tmp_path):
    html = r"""<html><head><meta property="og:image" content="https://mmbiz.qpic.cn/c/0?wx_fmt=png"/></head><body>
<script>
window.msg_title = window.title = '标题X' || '';
var d = {
  user_name: 'gh_abc123',
  nick_name: '杨祥博士',
  author: '',
  content_noencode: '第一段\x0a\x0a第二段 \x26lt;a class=\x26quot;wx_topic_link\x26quot; topic-id=\x26quot;x1\x26quot;\x26gt;#话题\x26lt;\/a\x26gt; 结尾\u3002',
};
</script></body></html>"""
    r = await run(mk_handler(html), tmp_path)
    assert r.author == "杨祥博士"
    assert r.title == "标题X"
    assert "\\x" not in r.text and "<" not in r.text and "&lt;" not in r.text and "wx_topic_link" not in r.text
    assert r.text == "第一段\n第二段 #话题 结尾。"


async def test_og_description_with_literal_escapes_cleaned(tmp_path):
    html = r"""<html><head><meta property="og:description" content="甲\x0a\x0a乙"/></head><body></body></html>"""
    r = await run(mk_handler(html), tmp_path)
    assert r.text == "甲\n乙"


async def test_author_from_user_name_fallback(tmp_path):
    html = """<html><body><script>var o = {user_name: 'gh_x'};</script><div id="js_content"><p>a</p></div></body></html>"""
    r = await run(mk_handler(html), tmp_path)
    assert r.author == "gh_x"


async def test_image_cap_10(tmp_path):
    calls = []
    r = await run(mk_handler(page(imgs=15), calls), tmp_path)
    assert len(r.items) == 10
    assert len([c for c in calls if c.url.host == "mmbiz.qpic.cn"]) == 10


async def test_failed_image_skipped(tmp_path):
    r = await run(mk_handler(page(imgs=2), img_status=403), tmp_path)
    assert r.items == [] and r.text


@pytest.mark.parametrize("marker", ["环境异常", "请完成安全验证", "secitptpage"])
async def test_verification_page(tmp_path, marker):
    with pytest.raises(DownloadError, match="验证拦截"):
        await run(mk_handler(f"<html><body>{marker}</body></html>"), tmp_path)


async def test_timeout_retry_then_success(tmp_path, monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda *_: real_sleep(0))
    n = {"c": 0}

    def h(req):
        if req.url.host == "mp.weixin.qq.com":
            n["c"] += 1
            if n["c"] < 3:
                raise httpx.ReadTimeout("slow", request=req)
            return httpx.Response(200, text=page())
        return httpx.Response(200, content=b"x")

    r = await run(h, tmp_path)
    assert n["c"] == 3 and r.text


async def test_timeout_exhausted_keeps_class_name(tmp_path, monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda *_: real_sleep(0))

    def h(req):
        raise httpx.ConnectTimeout("", request=req)

    with pytest.raises(DownloadError, match="ConnectTimeout"):
        await run(h, tmp_path)


def _long_result(n):
    return MediaResult(title="长文标题", author="号", text="字" * n, source_url=URL, source="wechat")


def test_long_text_truncated_html():
    out = build_text_html(_long_result(10000))
    assert "全文请点下方原帖查看" in out
    assert len(out) < 4096
    assert "字" * (HTML_FALLBACK_TEXT_CHARS + 1) not in out


def test_title_in_html_and_not_duplicated_for_tweets():
    out = build_text_html(_long_result(50))
    assert out.startswith("<b>长文标题</b>\n<b>号</b>")
    tweet = MediaResult(title="hello world", text="hello world and more", author="a")
    assert "<b>hello world</b>" not in build_text_html(tweet)


def test_rich_message_with_title(tmp_path):
    items = []
    for i in range(3):
        p = tmp_path / f"{i}.jpg"
        p.write_bytes(b"x")
        items.append(MediaItem(path=p, kind="photo"))
    msg = build_rich_photo_message(_long_result(10000), items)
    blocks = msg.blocks
    assert isinstance(blocks[0], InputRichBlockCollage)
    assert isinstance(blocks[1], InputRichBlockParagraph)
    assert blocks[1].text.text == "长文标题"
    quote = blocks[3]
    assert "全文请点下方原帖查看" in quote.blocks[0].text
    assert len(quote.blocks[0].text) <= HTML_FALLBACK_TEXT_CHARS + 20


# ---- ordered blocks ----

def _inline_page(parts):
    return (
        '<html><head><meta property="og:title" content="T"/></head><body>'
        '<a id="js_name">号</a><div id="js_content">' + parts + "</div></body></html>"
    )


def _img(n):
    return f'<p><img data-src="{IMG.format(n=n)}"/></p>'


def _seq(r):
    return [b.kind if b.kind == "photo" else b.kind for b in r.blocks]


async def test_blocks_interleaved_order(tmp_path):
    h = _inline_page(f"<p>甲</p>{_img(0)}<section>乙<br>丙</section>{_img(1)}<h2>小标题</h2><p>丁</p>")
    r = await run(mk_handler(h), tmp_path)
    assert _seq(r) == ["paragraph", "photo", "paragraph", "paragraph", "photo", "heading", "paragraph"]
    assert [b.text for b in r.blocks if b.kind != "photo"] == ["甲", "乙", "丙", "小标题", "丁"]
    assert [b.photo_index for b in r.blocks if b.kind == "photo"] == [0, 1]
    assert len(r.items) == 2
    assert r.text == "甲\n乙\n丙\n小标题\n丁"


async def test_blocks_failed_image_skipped(tmp_path):
    h = _inline_page(f"<p>甲</p>{_img(0)}<p>乙</p>")
    r = await run(mk_handler(h, img_status=404), tmp_path)
    assert _seq(r) == ["paragraph", "paragraph"]
    assert r.items == []


async def test_blocks_photo_index_after_failure(tmp_path):
    def handler(req):
        if req.url.host == "mp.weixin.qq.com":
            return httpx.Response(200, text=_inline_page(f"<p>甲</p>{_img(0)}{_img(1)}"))
        return httpx.Response(404 if "abc0" in str(req.url) else 200, content=b"I")

    r = await run(handler, tmp_path)
    assert [(b.kind, b.photo_index) for b in r.blocks] == [("paragraph", None), ("photo", 0)]


async def test_blocks_truncation_on_boundary(tmp_path):
    paras = "".join(f"<p>{'字' * 1000}</p>" for _ in range(100))
    h = _inline_page(f"<p>头</p>{_img(0)}{paras}{_img(1)}")
    r = await run(mk_handler(h), tmp_path)
    assert r.blocks[1].kind == "photo"
    assert r.blocks[-1].text.endswith("全文请点下方原帖查看）")
    assert all(b.kind != "photo" for b in r.blocks[2:])
    assert all(len(b.text) in (1000, len(r.blocks[-1].text)) for b in r.blocks[2:])
    assert sum(len(b.text or '') for b in r.blocks) <= MAX_TOTAL_ARTICLE_CHARS


def test_ordered_rich_message(tmp_path):
    items = []
    for i in range(2):
        p = tmp_path / f"{i}.jpg"
        p.write_bytes(b"x")
        items.append(MediaItem(path=p, kind="photo"))
    res = MediaResult(
        title="标题", author="号", source_url=URL, items=items,
        blocks=[
            ContentBlock(kind="paragraph", text="a"),
            ContentBlock(kind="photo", photo_index=0),
            ContentBlock(kind="heading", text="h"),
            ContentBlock(kind="photo", photo_index=1),
            ContentBlock(kind="paragraph", text="b"),
        ],
    )
    bl = build_ordered_rich_message(res).blocks
    kinds = [type(b) for b in bl]
    assert kinds == [
        InputRichBlockParagraph, InputRichBlockParagraph, InputRichBlockParagraph, InputRichBlockPhoto,
        InputRichBlockSectionHeading, InputRichBlockPhoto, InputRichBlockParagraph, InputRichBlockParagraph,
    ]
    assert bl[0].text.text == "标题"
    assert bl[-1].text.url == URL


def _mk_article(tmp_path, long):
    items = []
    for i in range(2):
        p = tmp_path / f"{i}.jpg"
        p.write_bytes(b"x")
        items.append(MediaItem(path=p, kind="photo"))
    big = "字" * (300 if long else 10)
    return MediaResult(
        title="标题", author="号", source_url=URL, items=items,
        blocks=[
            ContentBlock(kind="paragraph", text=big),
            ContentBlock(kind="photo", photo_index=0),
            ContentBlock(kind="heading", text="h"),
            ContentBlock(kind="photo", photo_index=1),
            ContentBlock(kind="paragraph", text="b"),
        ],
    )


def test_short_article_not_collapsed(tmp_path):
    bl = build_ordered_rich_message(_mk_article(tmp_path, False)).blocks
    assert not any(isinstance(b, InputRichBlockDetails) for b in bl)
    assert len(bl) == 2 + 5 + 1


def test_long_article_collapsed_after_two_blocks(tmp_path):
    bl = build_ordered_rich_message(_mk_article(tmp_path, True)).blocks
    # title, author, 2 preview blocks, Details, source link
    assert [type(b) for b in bl] == [
        InputRichBlockParagraph, InputRichBlockParagraph, InputRichBlockParagraph, InputRichBlockPhoto,
        InputRichBlockDetails, InputRichBlockParagraph,
    ]
    d = bl[4]
    assert d.is_open is False
    assert d.summary == "展开全文"
    assert [type(b) for b in d.blocks] == [InputRichBlockSectionHeading, InputRichBlockPhoto, InputRichBlockParagraph]
    assert bl[-1].text.url == URL


class _Job:
    id = "j"
    chat_id = 1
    reply_to = None
    message_thread_id = None


class _FakeBot:
    def __init__(self, fail_times):
        self.fail_times = fail_times
        self.sent = []

    async def send_rich_message(self, **kw):
        self.sent.append(kw["rich_message"])
        if len(self.sent) <= self.fail_times:
            raise RuntimeError("rejected")


async def test_details_failure_falls_back_to_expanded(tmp_path):
    res = _mk_article(tmp_path, True)
    bot = _FakeBot(1)
    assert await send_ordered_article(bot, _Job(), res) is True
    assert len(bot.sent) == 2
    assert any(isinstance(b, InputRichBlockDetails) for b in bot.sent[0].blocks)
    assert not any(isinstance(b, InputRichBlockDetails) for b in bot.sent[1].blocks)
    assert len(bot.sent[1].blocks) == 2 + 5 + 1


async def test_both_ordered_attempts_fail(tmp_path):
    bot = _FakeBot(5)
    assert await send_ordered_article(bot, _Job(), _mk_article(tmp_path, True)) is False
    assert len(bot.sent) == 2


# ---- multi-message splitting (30000 chars per RichMessage) ----

from tgvideobot.bot import MAX_ARTICLE_PARTS, build_ordered_rich_messages, split_article_blocks  # noqa: E402
from tgvideobot.downloaders.wechat import TRUNCATION_NOTICE  # noqa: E402
from aiogram.types import InputRichBlockTable  # noqa: E402


def _para_result(n_paras, size=1000, tmp_path=None, with_table=False):
    blocks = [ContentBlock(kind="paragraph", text=f"{i}" + "字" * (size - 1)) for i in range(n_paras)]
    if with_table:
        blocks.insert(2, ContentBlock(kind="table", rows=[["a", "b"], ["1", "2"]]))
    return MediaResult(title="长文", author="号", source_url=URL, text="x", blocks=blocks)


def test_6338_chars_single_message():
    res = _para_result(7, 906, with_table=True)  # ~6.3k chars
    msgs = build_ordered_rich_messages(res)
    assert len(msgs) == 1
    bl = msgs[0].blocks
    assert bl[0].text.text == "长文" and "(1/" not in bl[0].text.text
    d = next(b for b in bl if isinstance(b, InputRichBlockDetails))
    assert d.summary == "展开全文"
    assert any(isinstance(b, InputRichBlockTable) for b in d.blocks)
    assert bl[-1].text.url == URL


def test_split_over_limit_into_parts_without_cutting_table():
    res = _para_result(35, 1000, with_table=True)  # 35k chars -> 2 parts
    parts = split_article_blocks(res.blocks)
    assert len(parts) == 2
    assert sum(1 for p in parts for b in p if b.kind == "table") == 1
    msgs = build_ordered_rich_messages(res)
    assert len(msgs) == 2
    first, last = msgs[0].blocks, msgs[1].blocks
    assert first[0].text.text == "长文 (1/2)"
    d1 = next(b for b in first if isinstance(b, InputRichBlockDetails))
    assert d1.summary == "展开全文 (1/2)" and d1.is_open is False
    assert not any(getattr(b, "text", None) is not None and getattr(b.text, "url", None) == URL for b in first)
    d2 = next(b for b in last if isinstance(b, InputRichBlockDetails))
    assert d2.summary == "展开第 2/2 部分" and d2.is_open is False
    assert last[-1].text.url == URL


def test_over_max_parts_truncated_with_notice():
    res = _para_result(100, 1000)  # 100k chars
    msgs = build_ordered_rich_messages(res)
    assert len(msgs) == MAX_ARTICLE_PARTS
    assert msgs[-1].blocks[-2].text == TRUNCATION_NOTICE
    assert msgs[-1].blocks[-1].text.url == URL


def test_single_huge_paragraph_split_safely():
    blk = ContentBlock(kind="paragraph", text="字" * 70000)
    parts = split_article_blocks([blk])
    assert len(parts) == 3 and all(len(p) == 1 and len(p[0].text) <= 30000 for p in parts)
    assert sum(len(p[0].text) for p in parts) == 70000


async def test_send_multi_parts_in_order():
    bot = _FakeBot(0)
    assert await send_ordered_article(bot, _Job(), _para_result(35, 1000)) is True
    assert len(bot.sent) == 2
