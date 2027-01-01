from __future__ import annotations

import dataclasses
import html
import logging
import re
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.filters import Command, CommandObject
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    FSInputFile,
    InputMediaAudio,
    InputMediaPhoto,
    InputMediaVideo,
    InputRichBlockAudio,
    InputRichBlockBlockQuotation,
    InputRichBlockCollage,
    InputRichBlockExpandableBlockQuotation,
    InputRichBlockDivider,
    InputRichBlockMathematicalExpression,
    InputRichBlockParagraph,
    InputRichBlockPhoto,
    InputRichBlockVideo,
    InputRichBlockSectionHeading,
    InputRichBlockTable,
    RichBlockTableCell,
    InputRichMessage,
    Message,
    MessageOriginHiddenUser,
    MessageOriginUser,
    ReplyParameters,
    InputRichBlockDetails,
    RichTextBold,
    RichTextUrl,
)

from .config import Settings
from .models import ContentBlock, MediaResult
from .pipeline import Job, Pipeline, QueueFullError
from .urls import extract_urls, filter_supported_urls

log = logging.getLogger(__name__)


STATUS_TEXT = {
    "queued": "⏳ 排队中...",
    "downloading": "⬇️ 下载中...",
    "uploading": "⬆️ 上传中...",
}


async def _safe_edit(bot: Bot, job: Job, text: str) -> bool:
    """Edit the job's status message in place. Returns False if it could not be edited."""
    if job.status_message_id is None:
        return False
    try:
        await bot.edit_message_text(text, chat_id=job.chat_id, message_id=job.status_message_id)
        return True
    except TelegramBadRequest as e:
        log.debug("edit status message failed (job %s): %s", job.id, e)
        return "not modified" in str(e)


HIDDEN_HINT = "对方开启了转发隐私，请让对方发 /id 获取 ID"
USER_USAGE = (
    "用法：\n/{cmd} <user_id>\n或 Reply 对方的消息后发送 /{cmd}\n或把对方的消息转发给我，再 Reply 该转发消息发送 /{cmd}"
)


def _reply_target(m: Message) -> tuple[Optional[int], Optional[str]]:
    """Resolve user id from the replied message. Returns (user_id, error_hint)."""
    r = getattr(m, "reply_to_message", None)
    if r is None:
        return None, None
    fo = getattr(r, "forward_origin", None)
    if isinstance(fo, MessageOriginUser):
        return fo.sender_user.id, None
    if isinstance(fo, MessageOriginHiddenUser):
        return None, HIDDEN_HINT
    fu = getattr(r, "from_user", None)
    if fu is None:
        return None, "无法识别被回复消息的发送者"
    if fu.is_bot:
        return None, "被回复的消息来自 Bot，请回复真人用户的消息"
    return fu.id, None


def resolve_target_user(m: Message, arg: str) -> tuple[Optional[int], Optional[str]]:
    """Priority: command arg > replied/forwarded message. Returns (user_id, error)."""
    arg = (arg or "").strip()
    if arg:
        tok = arg.split()[0]
        if tok.isdigit() and int(tok) > 0:
            return int(tok), None
        return None, "user_id 必须是正整数"
    return _reply_target(m)


def _user_link(user_id: int) -> str:
    return f'<a href="tg://user?id={user_id}">{user_id}</a>'


def _chat_link(chat_id: int) -> str:
    sid = str(chat_id)
    if chat_id < 0 and sid.startswith("-100") and len(sid) > 4:
        return f'<a href="https://t.me/c/{sid[4:]}/1">{chat_id}</a>'
    return sid


async def _answer_html(m: Message, text: str) -> None:
    """Send HTML text; if Telegram rejects it (e.g. unknown tg://user link), fall back to plain text."""
    try:
        await m.answer(text, parse_mode="HTML")
    except TelegramBadRequest as e:
        log.warning("HTML reply rejected, falling back to plain text: %s", e)
        await m.answer(html.unescape(re.sub(r"<[^>]+>", "", text)), parse_mode=None)


def _thread_kwargs(thread_id: Optional[int]) -> dict:
    return {"message_thread_id": thread_id} if thread_id is not None else {}


async def handle_message(m: Message, s: Settings, pipeline_getter) -> None:
    """Auto-enqueue supported links from text/caption; silently ignore everything else."""
    if m.from_user and m.from_user.is_bot:
        return
    if not s.is_allowed(m.from_user.id if m.from_user else None, m.chat.id):
        return
    text = f"{m.text or ''}\n{m.caption or ''}"
    urls = filter_supported_urls(extract_urls(text), s.EXTRA_SUPPORTED_DOMAINS)
    if not urls:
        return
    thread_id = getattr(m, "message_thread_id", None)
    for url in urls:
        job = Job(
            url=url,
            chat_id=m.chat.id,
            user_id=m.from_user.id if m.from_user else 0,
            reply_to=m.message_id,
            message_thread_id=thread_id,
        )
        status = await m.reply(STATUS_TEXT["queued"])
        job.status_message_id = status.message_id
        try:
            pipeline_getter().submit(job)
        except QueueFullError:
            await _safe_edit(status.bot, job, "Queue is full, please try again later.")
            return


def create_bot(s: Settings) -> Bot:
    session = None
    if s.BOT_API_BASE_URL:
        session = AiohttpSession(
            api=TelegramAPIServer.from_base(s.BOT_API_BASE_URL, is_local=s.BOT_API_LOCAL_MODE)
        )
    return Bot(token=s.BOT_TOKEN, session=session)


def build_router(s: Settings, pipeline_getter) -> Router:
    """pipeline_getter: callable returning the Pipeline (allows late binding)."""
    router = Router()

    def allowed(m: Message) -> bool:
        return s.is_allowed(m.from_user.id if m.from_user else None, m.chat.id)

    def denied_reply(m: Message) -> bool:
        # Only talk back in private chats; stay silent in groups.
        return m.chat.type == "private"

    @router.message(Command("id"))
    async def show_id(m: Message):
        if m.from_user and m.from_user.is_bot:
            return
        lines = [
            f"chat_id: {_chat_link(m.chat.id)}",
            f"user_id: {_user_link(m.from_user.id) if m.from_user else 'unknown'}",
        ]
        thread_id = getattr(m, "message_thread_id", None)
        if thread_id is not None:
            lines.append(f"message_thread_id: {html.escape(str(thread_id))}")
        if getattr(m, "reply_to_message", None) is not None:
            uid, hint = _reply_target(m)
            if uid is not None:
                lines.append(f"replied_user_id: {_user_link(uid)}")
            elif hint:
                lines.append(html.escape(hint))
        await _answer_html(m, "\n".join(lines))

    async def _toggle(m: Message, command: CommandObject, add: bool):
        if m.from_user and m.from_user.is_bot:
            return
        private = m.chat.type == "private"
        admins = s.effective_admin_user_ids

        async def say(text: str):
            await _answer_html(m, text)

        if not admins:
            if private:
                await say("未配置 ADMIN_USER_IDS（或 ALLOWED_USER_IDS），已禁用群授权命令")
            return
        if not m.from_user or m.from_user.id not in admins:
            if private:
                await say("⛔ 无权限")
            return
        arg = (command.args or "").strip()
        if arg:
            try:
                target = int(arg.split()[0])
            except ValueError:
                await say(html.escape("用法：/allow [chat_id] 或 /disallow [chat_id]"))
                return
        else:
            target = m.chat.id
        if add:
            if target in s.ALLOWED_CHAT_IDS:
                await say(f"✅ {_chat_link(target)} 已在 ALLOWED_CHAT_IDS 中")
            elif s.chat_store.add(target):
                await say(f"✅ 已授权 {_chat_link(target)}")
            else:
                await say(f"✅ {_chat_link(target)} 已授权")
        else:
            if target in s.ALLOWED_CHAT_IDS:
                await say("该群来自环境变量 ALLOWED_CHAT_IDS，需修改 .env 并重启移除")
            elif s.chat_store.remove(target):
                await say(f"🗑️ 已取消授权 {_chat_link(target)}")
            else:
                await say(f"{_chat_link(target)} 不在动态授权列表中")

    @router.message(Command("allow"))
    async def allow(m: Message, command: CommandObject):
        await _toggle(m, command, True)

    @router.message(Command("disallow"))
    async def disallow(m: Message, command: CommandObject):
        await _toggle(m, command, False)

    async def _toggle_user(m: Message, command: CommandObject, add: bool):
        if m.from_user and m.from_user.is_bot:
            return
        private = m.chat.type == "private"
        admins = s.effective_admin_user_ids
        name = "allowuser" if add else "disallowuser"

        async def say(text: str):
            await _answer_html(m, text)

        if not admins:
            if private:
                await say("未配置 ADMIN_USER_IDS（或 ALLOWED_USER_IDS），已禁用用户授权命令")
            return
        if not m.from_user or m.from_user.id not in admins:
            if private:
                await say("⛔ 无权限")
            return
        target, err = resolve_target_user(m, command.args or "")
        if target is None:
            await say(html.escape(err or USER_USAGE.format(cmd=name)))
            return
        if add:
            if target in s.ALLOWED_USER_IDS:
                await say(f"✅ {_user_link(target)} 已在 ALLOWED_USER_IDS 中")
            elif s.user_store.add(target):
                await say(f"✅ 已授权用户 {_user_link(target)}")
            else:
                await say(f"✅ 用户 {_user_link(target)} 已在动态授权列表中")
        else:
            if target in s.ALLOWED_USER_IDS:
                await say("该用户来自环境变量 ALLOWED_USER_IDS，需修改 .env 并重启移除")
            elif s.user_store.remove(target):
                await say(f"🗑️ 已取消用户授权 {_user_link(target)}")
            else:
                await say(f"{_user_link(target)} 不在动态授权列表中")

    @router.message(Command("allowuser"))
    async def allowuser(m: Message, command: CommandObject):
        await _toggle_user(m, command, True)

    @router.message(Command("disallowuser"))
    async def disallowuser(m: Message, command: CommandObject):
        await _toggle_user(m, command, False)

    @router.message(Command("allowlist"))
    async def allowlist(m: Message):
        if m.from_user and m.from_user.is_bot:
            return
        private = m.chat.type == "private"
        admins = s.effective_admin_user_ids
        if not m.from_user or m.from_user.id not in admins:
            if private:
                await m.answer("⛔ 无权限")
            return

        def fmt(ids, link=_user_link) -> str:
            return ", ".join(link(i) for i in sorted(ids)) or "（空）"

        text = "\n".join(
            [
                "📋 白名单",
                f"管理员: {fmt(admins)}",
                "",
                f"静态用户 (.env): {fmt(s.ALLOWED_USER_IDS)}",
                f"动态用户 (JSON): {fmt(s.user_store.ids)}",
                f"静态群 (.env): {fmt(s.ALLOWED_CHAT_IDS, _chat_link)}",
                f"动态群 (JSON): {fmt(s.chat_store.ids, _chat_link)}",
                "",
                "（全部为空 = 公开模式）" if not s.all_allowed_users and not s.all_allowed_chats else "",
            ]
        ).rstrip()
        await _answer_html(m, text)

    @router.message(Command("help"))
    async def help_cmd(m: Message):
        if m.from_user and m.from_user.is_bot:
            return
        if not allowed(m):
            if denied_reply(m):
                await m.answer("⛔ Not authorized.")
            return
        lines = [
            "📖 命令",
            "/start — 开始使用",
            "/status — 查看下载/上传队列",
            "/id — 显示 chat_id / user_id（Reply 消息可查对方 ID）",
            "/help — 显示本帮助",
            "",
            "直接发送抖音 / YouTube / X / 小红书 / Apple Music 等链接即可下载。",
        ]
        if m.from_user and m.from_user.id in s.effective_admin_user_ids:
            lines += [
                "",
                "🔧 管理员命令",
                "/allow [chat_id] — 授权当前群或指定群",
                "/disallow [chat_id] — 取消群授权",
                "/allowuser [user_id] — 授权用户（可直接填 ID、Reply 对方消息、或 Reply 转发消息）",
                "/disallowuser [user_id] — 取消用户授权",
                "/allowlist — 查看当前白名单与管理员列表",
            ]
        await m.answer("\n".join(lines))

    @router.message(Command("start"))
    async def start(m: Message):
        if m.from_user and m.from_user.is_bot:
            return
        if not allowed(m):
            if denied_reply(m):
                await m.answer("⛔ Not authorized.")
            return
        await m.answer("Send me a Douyin / YouTube / X / Xiaohongshu link and I'll fetch the video.")

    @router.message(Command("status"))
    async def status(m: Message):
        if m.from_user and m.from_user.is_bot:
            return
        if not allowed(m):
            if denied_reply(m):
                await m.answer("⛔ Not authorized.")
            return
        st = pipeline_getter().get_stats()
        await m.answer(
            f"Downloading: {st['active_downloads']}/{st['download_concurrency']} "
            f"(queued {st['queued_downloads']})\n"
            f"Uploading: {st['active_uploads']}/{st['upload_concurrency']} "
            f"(queued {st['queued_uploads']})"
        )

    @router.message(F.text | F.caption)
    async def on_text(m: Message):
        await handle_message(m, s, pipeline_getter)

    return router


ALBUM_SIZE = 10
TEXT_LIMIT = 4096
COLLAPSE_TEXT_THRESHOLD = 200  # body longer than this is quoted collapsed
MAX_ARTICLE_TEXT_CHARS = 30000  # per RichMessage budget (sendRichMessage allows 32,768 chars)
HTML_FALLBACK_TEXT_CHARS = 3500  # legacy HTML send_message path is capped at 4,096 chars
TRUNCATION_NOTICE = "…（全文请点下方原帖查看）"


def _article_title(result: MediaResult) -> str:
    """Title to show above the author; empty when it merely echoes the body (e.g. tweets)."""
    title = (result.title or "").strip()
    body = (result.text or "").strip()
    if not title:
        return ""
    if body and body.startswith(title.rstrip("…").strip()):
        return ""
    return title


def _clip_article_text(body: str) -> str:
    if len(body) <= HTML_FALLBACK_TEXT_CHARS:
        return body
    return body[:HTML_FALLBACK_TEXT_CHARS].rstrip() + TRUNCATION_NOTICE


def build_text_html(result: MediaResult, *, expandable: Optional[bool] = None, limit: int = TEXT_LIMIT) -> str:
    """Author link + quoted body + source link, as Telegram-compatible HTML."""
    head = ""
    title = _article_title(result)
    if title:
        head = f"<b>{html.escape(title)}</b>\n"
    if result.author:
        a = html.escape(result.author)
        head += f'<b><a href="{html.escape(result.author_url, quote=True)}">{a}</a></b>\n' if result.author_url else f"<b>{a}</b>\n"
    foot = f'\n<a href="{html.escape(result.source_url, quote=True)}">🔗 原帖</a>' if result.source_url else ""
    body = _clip_article_text((result.text or "").strip())
    room = max(limit - len(head) - len(foot) - 60, 100)
    if len(body) > room:
        body = body[: room - 1] + "…"
    if expandable is None:
        expandable = len(body) > COLLAPSE_TEXT_THRESHOLD
    tag = "blockquote expandable" if expandable else "blockquote"
    quote = f"<{tag}>{html.escape(body)}</blockquote>" if body else ""
    return f"{head}{quote}{foot}"


async def send_post_text(bot: Bot, job: Job, result: MediaResult) -> None:
    """Send the post body as a RichMessage (Bot API sendRichMessage); fall back to a
    plain HTML message with an expandable blockquote if the server rejects it."""
    if not result.text:
        return
    body = build_text_html(result)
    try:
        await bot.send_rich_message(
            chat_id=job.chat_id,
            rich_message=InputRichMessage(html=body),
            reply_parameters=ReplyParameters(message_id=job.reply_to) if job.reply_to else None,
            **_thread_kwargs(job.message_thread_id),
        )
        return
    except Exception as e:  # unsupported by this Bot API server / malformed rich html
        log.warning("send_rich_message failed (job %s), falling back to HTML: %s", job.id, e)
    await bot.send_message(
        chat_id=job.chat_id,
        text=body,
        parse_mode="HTML",
        reply_to_message_id=job.reply_to,
        disable_web_page_preview=True,
        **_thread_kwargs(job.message_thread_id),
    )


def _rich_video_block(it) -> InputRichBlockVideo:
    return InputRichBlockVideo(
        video=InputMediaVideo(
            media=FSInputFile(it.path),
            width=it.width,
            height=it.height,
            duration=int(it.duration) if it.duration else None,
            thumbnail=FSInputFile(it.thumbnail) if it.thumbnail else None,
            supports_streaming=True,
        )
    )


def build_rich_photo_message(result: MediaResult, photos, *, limit: int = TEXT_LIMIT, videos=()) -> InputRichMessage:
    """One rich message: video(s) + photo / collage + author link + expandable body + source link."""
    # Local files are embedded directly in the media blocks; aiogram turns each
    # FSInputFile into an attach://<uuid> multipart field.
    video_blocks = [_rich_video_block(it) for it in videos]
    blocks = [InputRichBlockPhoto(photo=InputMediaPhoto(media=FSInputFile(it.path))) for it in photos]
    # A Collage holds at most ALBUM_SIZE photos; split more into several media
    # blocks in the same message (a lone leftover photo becomes a plain Photo).
    out = list(video_blocks)
    for i in range(0, len(blocks), ALBUM_SIZE):
        chunk = blocks[i : i + ALBUM_SIZE]
        out.append(chunk[0] if len(chunk) == 1 else InputRichBlockCollage(blocks=chunk))
    title = _article_title(result)
    if title:
        out.append(InputRichBlockParagraph(text=RichTextBold(text=title)))
    if result.author:
        name = RichTextBold(text=result.author)
        if result.author_url:
            name = RichTextUrl(text=name, url=result.author_url)
        out.append(InputRichBlockParagraph(text=name))
    body = _clip_article_text((result.text or "").strip())
    if body:
        room = max(limit - len(result.author or "") - len(title) - 100, 100)
        if len(body) > room:
            body = body[: room - 1] + "…"
        quote_cls = (
            InputRichBlockExpandableBlockQuotation
            if len(body) > COLLAPSE_TEXT_THRESHOLD
            else InputRichBlockBlockQuotation
        )
        out.append(quote_cls(blocks=[InputRichBlockParagraph(text=body)]))
    if result.source_url:
        out.append(InputRichBlockParagraph(text=RichTextUrl(text="🔗 原帖", url=result.source_url)))
    return InputRichMessage(blocks=out)


def _audio_text_blocks(result: MediaResult, limit: int = TEXT_LIMIT) -> list:
    out: list = []
    title = _article_title(result)
    if title:
        out.append(InputRichBlockParagraph(text=RichTextBold(text=title)))
    ab = _author_block(result)
    if ab:
        out.append(ab)
    body = _clip_article_text((result.text or "").strip())
    if body:
        room = max(limit - len(result.author or "") - len(title) - 100, 100)
        if len(body) > room:
            body = body[: room - 1] + "…"
        quote_cls = (
            InputRichBlockExpandableBlockQuotation
            if len(body) > COLLAPSE_TEXT_THRESHOLD
            else InputRichBlockBlockQuotation
        )
        out.append(quote_cls(blocks=[InputRichBlockParagraph(text=body)]))
    sb = _source_block(result)
    if sb:
        out.append(sb)
    return out


def build_rich_audio_message(result: MediaResult, item, *, limit: int = TEXT_LIMIT) -> InputRichMessage:
    """One rich message: audio player + bold title + show/author + collapsible notes + source link."""
    audio = InputRichBlockAudio(
        audio=InputMediaAudio(
            media=FSInputFile(item.path),
            duration=int(item.duration) if item.duration else None,
            performer=result.author,
            title=result.title,
            thumbnail=FSInputFile(item.thumbnail) if item.thumbnail else None,
        )
    )
    return InputRichMessage(blocks=[audio, *_audio_text_blocks(result, limit)])


async def send_audio_result(bot: Bot, job: Job, result: MediaResult, item) -> None:
    """Single rich message with the audio; falls back to send_audio + a separate text message."""
    try:
        await bot.send_rich_message(
            chat_id=job.chat_id,
            rich_message=build_rich_audio_message(result, item),
            reply_parameters=ReplyParameters(message_id=job.reply_to) if job.reply_to else None,
            **_thread_kwargs(job.message_thread_id),
        )
        return
    except Exception as e:
        log.warning("audio send_rich_message failed (job %s), falling back to send_audio: %s", job.id, e)
    await bot.send_audio(
        chat_id=job.chat_id,
        audio=FSInputFile(item.path),
        title=result.title,
        performer=result.author,
        duration=int(item.duration) if item.duration else None,
        thumbnail=FSInputFile(item.thumbnail) if item.thumbnail else None,
        reply_parameters=ReplyParameters(message_id=job.reply_to) if job.reply_to else None,
        **_thread_kwargs(job.message_thread_id),
    )
    if result.text or result.source_url:
        body = build_text_html(dataclasses.replace(result, title=None))
        try:
            await bot.send_rich_message(
                chat_id=job.chat_id,
                rich_message=InputRichMessage(html=body),
                reply_parameters=ReplyParameters(message_id=job.reply_to) if job.reply_to else None,
                **_thread_kwargs(job.message_thread_id),
            )
        except Exception as e:
            log.warning("fallback text send_rich_message failed (job %s): %s", job.id, e)
            await bot.send_message(
                chat_id=job.chat_id,
                text=body,
                parse_mode="HTML",
                reply_to_message_id=job.reply_to,
                disable_web_page_preview=True,
                **_thread_kwargs(job.message_thread_id),
            )


ORDERED_PREVIEW_BLOCKS = 2
DETAILS_SUMMARY = "展开全文"
MAX_ARTICLE_PARTS = 3
MAX_TOTAL_ARTICLE_CHARS = MAX_ARTICLE_TEXT_CHARS * MAX_ARTICLE_PARTS


def _block_chars(b: ContentBlock) -> int:
    if b.kind == "table":
        return sum(len(c) for r in (b.rows or []) for c in r)
    if b.kind in ("photo", "divider"):
        return 0
    return len(b.text or "")


def _valid_blocks(result: MediaResult) -> list[ContentBlock]:
    out = []
    for b in result.blocks:
        if b.kind == "photo":
            if b.photo_index is None or not (0 <= b.photo_index < len(result.items)):
                continue
        elif b.kind == "table":
            if not b.rows:
                continue
        elif b.kind != "divider" and not b.text:
            continue
        out.append(b)
    return out


def _split_long_text(text: str, max_chars: int) -> list[str]:
    """Cut an over-long text into pieces <= max_chars, preferring newline / sentence ends."""
    pieces = []
    rest = text
    while len(rest) > max_chars:
        window = rest[:max_chars]
        cut = max(window.rfind(ch) for ch in ("\n", "。", "！", "？", ". ", "；"))
        cut = cut + 1 if cut >= max_chars // 2 else max_chars
        pieces.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        pieces.append(rest)
    return [p for p in pieces if p]


def split_article_blocks(
    blocks: list[ContentBlock], max_chars: int = MAX_ARTICLE_TEXT_CHARS, max_parts: int = MAX_ARTICLE_PARTS
) -> list[list[ContentBlock]]:
    """Group blocks into parts of <= max_chars text each, cutting only on block boundaries
    (tables are never split; a single paragraph longer than max_chars is cut by characters).
    At most max_parts parts are returned; anything beyond is dropped."""
    parts: list[list[ContentBlock]] = []
    cur: list[ContentBlock] = []
    used = 0
    for b in blocks:
        units = [b]
        if b.kind in ("paragraph", "heading") and len(b.text or "") > max_chars:
            units = [ContentBlock(kind=b.kind, text=t) for t in _split_long_text(b.text, max_chars)]
        for u in units:
            n = _block_chars(u)
            if cur and used + n > max_chars:
                parts.append(cur)
                cur, used = [], 0
            cur.append(u)
            used += n
    if cur:
        parts.append(cur)
    return parts[:max_parts]


def _to_rich_block(b: ContentBlock, result: MediaResult):
    if b.kind == "photo":
        return InputRichBlockPhoto(photo=InputMediaPhoto(media=FSInputFile(result.items[b.photo_index].path)))
    if b.kind == "divider":
        return InputRichBlockDivider()
    if b.kind == "table":
        return InputRichBlockTable(
            cells=[
                [
                    RichBlockTableCell(align="left", valign="middle", text=c or None, is_header=(ri == 0))
                    for c in row
                ]
                for ri, row in enumerate(b.rows)
            ],
            is_bordered=True,
            is_striped=True,
            is_compact=True,
        )
    if b.kind == "math":
        return InputRichBlockMathematicalExpression(expression=b.text)
    if b.kind == "heading":
        return InputRichBlockSectionHeading(text=b.text, size=2)
    return InputRichBlockParagraph(text=b.text)


def _author_block(result: MediaResult):
    if not result.author:
        return None
    name = RichTextBold(text=result.author)
    if result.author_url:
        name = RichTextUrl(text=name, url=result.author_url)
    return InputRichBlockParagraph(text=name)


def _source_block(result: MediaResult):
    if not result.source_url:
        return None
    return InputRichBlockParagraph(text=RichTextUrl(text="🔗 原帖", url=result.source_url))


def build_ordered_rich_messages(result: MediaResult, *, collapse: bool = True) -> list[InputRichMessage]:
    """The ordered article as one rich message, or several (<= MAX_ARTICLE_PARTS) when its text
    exceeds MAX_ARTICLE_TEXT_CHARS. Every message cuts on block boundaries."""
    valid = _valid_blocks(result)
    chunks = split_article_blocks(valid) or [[]]
    n = len(chunks)
    title = _article_title(result)
    author = _author_block(result)
    source = _source_block(result)

    if n == 1:
        head: list = []
        if title:
            head.append(InputRichBlockParagraph(text=RichTextBold(text=title)))
        if author:
            head.append(author)
        content = [_to_rich_block(b, result) for b in chunks[0]]
        text_len = sum(_block_chars(b) for b in chunks[0])
        foot = [source] if source else []
        if collapse and text_len > COLLAPSE_TEXT_THRESHOLD and len(content) > ORDERED_PREVIEW_BLOCKS:
            content = content[:ORDERED_PREVIEW_BLOCKS] + [
                InputRichBlockDetails(summary=DETAILS_SUMMARY, blocks=content[ORDERED_PREVIEW_BLOCKS:], is_open=False)
            ]
        return [InputRichMessage(blocks=head + content + foot)]

    dropped = sum(len(c) for c in chunks) < len(valid)
    msgs: list[InputRichMessage] = []
    for k, chunk in enumerate(chunks, 1):
        label = f"{title} ({k}/{n})" if title else f"({k}/{n})"
        content = [_to_rich_block(b, result) for b in chunk]
        out: list = []
        if k == 1:
            out.append(InputRichBlockParagraph(text=RichTextBold(text=label)))
            if author:
                out.append(author)
            if collapse:
                out += content[:ORDERED_PREVIEW_BLOCKS]
                rest = content[ORDERED_PREVIEW_BLOCKS:]
                if rest:
                    out.append(InputRichBlockDetails(summary=f"{DETAILS_SUMMARY} ({k}/{n})", blocks=rest, is_open=False))
            else:
                out += content
        else:
            out.append(InputRichBlockParagraph(text=RichTextBold(text=f"续 · {label}")))
            if collapse:
                out.append(InputRichBlockDetails(summary=f"展开第 {k}/{n} 部分", blocks=content, is_open=False))
            else:
                out += content
        if k == n:
            if dropped and not (chunk and chunk[-1].kind == "paragraph" and chunk[-1].text == TRUNCATION_NOTICE):
                out.append(InputRichBlockParagraph(text=TRUNCATION_NOTICE))
            if source:
                out.append(source)
        msgs.append(InputRichMessage(blocks=out))
    return msgs


def build_ordered_rich_message(result: MediaResult, *, collapse: bool = True) -> InputRichMessage:
    """First (usually only) rich message of the ordered article; see build_ordered_rich_messages."""
    return build_ordered_rich_messages(result, collapse=collapse)[0]


async def send_ordered_article(bot: Bot, job: Job, result: MediaResult) -> bool:
    """Send the ordered article as 1..N rich messages (collapsed, then fully expanded per message).
    True once the first message is out; False if it could not be sent at all."""
    collapsed = build_ordered_rich_messages(result)
    expanded = None
    sent_any = False
    for idx, cmsg in enumerate(collapsed):
        attempts = []
        if any(isinstance(b, InputRichBlockDetails) for b in cmsg.blocks):
            attempts.append(("with Details", cmsg))
        attempts.append(("expanded", None))
        ok = False
        for label, msg in attempts:
            if msg is None:
                if expanded is None:
                    expanded = build_ordered_rich_messages(result, collapse=False)
                msg = expanded[idx]
            try:
                await bot.send_rich_message(
                    chat_id=job.chat_id,
                    rich_message=msg,
                    reply_parameters=ReplyParameters(message_id=job.reply_to) if job.reply_to else None,
                    **_thread_kwargs(job.message_thread_id),
                )
                ok = True
                break
            except Exception as e:
                nxt = "full-expanded ordered article" if label == "with Details" else "photos + text"
                log.warning(
                    "ordered send_rich_message part %d/%d (%s) failed (job %s), falling back to %s: %s",
                    idx + 1, len(collapsed), label, job.id, nxt, e,
                )
        if not ok:
            if not sent_any:
                return False
            continue
        sent_any = True
    return sent_any


async def send_photos_with_text(bot: Bot, job: Job, result: MediaResult, photos, videos=()) -> bool:
    """Try a single rich message holding videos/photos + text. True on success."""
    if not (photos or videos) or not (result.text or result.author or result.source_url):
        return False
    try:
        await bot.send_rich_message(
            chat_id=job.chat_id,
            rich_message=build_rich_photo_message(result, photos, videos=videos),
            reply_parameters=ReplyParameters(message_id=job.reply_to) if job.reply_to else None,
            **_thread_kwargs(job.message_thread_id),
        )
        return True
    except Exception as e:
        log.warning("combined send_rich_message failed (job %s), falling back to separate media + text: %s", job.id, e)
        return False


async def send_photos(bot: Bot, job: Job, items) -> None:
    for i in range(0, len(items), ALBUM_SIZE):
        chunk = items[i : i + ALBUM_SIZE]
        if len(chunk) == 1:
            await bot.send_photo(
                chat_id=job.chat_id,
                photo=FSInputFile(chunk[0].path),
                reply_to_message_id=job.reply_to,
                **_thread_kwargs(job.message_thread_id),
            )
        else:
            await bot.send_media_group(
                chat_id=job.chat_id,
                media=[InputMediaPhoto(media=FSInputFile(it.path)) for it in chunk],
                reply_to_message_id=job.reply_to,
                **_thread_kwargs(job.message_thread_id),
            )


def make_uploader(bot: Bot):
    async def upload(job: Job, result: MediaResult) -> None:
        audios = [i for i in result.items if i.kind == "audio"]
        if audios:
            for a in audios:
                await send_audio_result(bot, job, result, a)
            return
        videos = [i for i in result.items if i.kind not in ("photo", "audio")]
        photos = [i for i in result.items if i.kind == "photo"]
        if videos and await send_photos_with_text(bot, job, result, photos, videos):
            return
        for item in videos:
            await bot.send_video(
                chat_id=job.chat_id,
                video=FSInputFile(item.path),
                caption=None if result.text else ((result.title or "")[:1024] or None),
                duration=int(item.duration) if item.duration else None,
                width=item.width,
                height=item.height,
                thumbnail=FSInputFile(item.thumbnail) if item.thumbnail else None,
                reply_to_message_id=job.reply_to,
                supports_streaming=True,
                **_thread_kwargs(job.message_thread_id),
            )
        if result.blocks and not videos and await send_ordered_article(bot, job, result):
            return
        if photos:
            if await send_photos_with_text(bot, job, result, photos):
                return
            await send_photos(bot, job, photos)
        await send_post_text(bot, job, result)

    return upload


def make_stage_notifier(bot: Bot):
    async def on_stage(job: Job, stage: str) -> None:
        if job.status_message_id is None:
            return
        if stage == "done":
            try:
                await bot.delete_message(job.chat_id, job.status_message_id)
            except TelegramBadRequest as e:
                log.debug("delete status message failed (job %s): %s", job.id, e)
            return
        text = STATUS_TEXT.get(stage)
        if text:
            await _safe_edit(bot, job, text)

    return on_stage


def make_error_notifier(bot: Bot):
    async def notify(job: Job, err: str) -> None:
        text = f"⚠️ {err[:500]}" if _is_oversize(err) else f"❌ Failed\n{err[:500]}"
        if await _safe_edit(bot, job, text):
            return
        await bot.send_message(
            job.chat_id, text, reply_to_message_id=job.reply_to, **_thread_kwargs(job.message_thread_id)
        )

    return notify


def _is_oversize(err: str) -> bool:
    return "超过当前上限" in err
