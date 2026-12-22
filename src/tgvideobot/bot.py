from __future__ import annotations

import logging
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.filters import Command
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, Message

from .config import Settings
from .models import MediaResult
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


def make_uploader(bot: Bot):
    async def upload(job: Job, result: MediaResult) -> None:
        for item in result.items:
            await bot.send_video(
                chat_id=job.chat_id,
                video=FSInputFile(item.path),
                caption=(result.title or "")[:1024] or None,
                duration=int(item.duration) if item.duration else None,
                width=item.width,
                height=item.height,
                thumbnail=FSInputFile(item.thumbnail) if item.thumbnail else None,
                reply_to_message_id=job.reply_to,
                supports_streaming=True,
                **_thread_kwargs(job.message_thread_id),
            )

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
