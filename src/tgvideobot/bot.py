from __future__ import annotations

import logging
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.filters import Command
from aiogram.types import FSInputFile, Message

from .config import Settings
from .models import MediaResult
from .pipeline import Job, Pipeline, QueueFullError
from .urls import extract_urls

log = logging.getLogger(__name__)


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
        return s.is_allowed(m.from_user.id if m.from_user else None)

    @router.message(Command("start"))
    async def start(m: Message):
        if not allowed(m):
            return await m.answer("⛔ Not authorized.")
        await m.answer("Send me a Douyin / YouTube / ... link and I'll fetch the video.")

    @router.message(Command("status"))
    async def status(m: Message):
        if not allowed(m):
            return await m.answer("⛔ Not authorized.")
        st = pipeline_getter().get_stats()
        await m.answer(
            f"Downloading: {st['active_downloads']}/{st['download_concurrency']} "
            f"(queued {st['queued_downloads']})\n"
            f"Uploading: {st['active_uploads']}/{st['upload_concurrency']} "
            f"(queued {st['queued_uploads']})"
        )

    @router.message(F.text)
    async def on_text(m: Message):
        if not allowed(m):
            return await m.answer("⛔ Not authorized.")
        urls = extract_urls(m.text or "")
        if not urls:
            return await m.answer("No link found in your message.")
        for url in urls:
            job = Job(
                url=url,
                chat_id=m.chat.id,
                user_id=m.from_user.id if m.from_user else 0,
                reply_to=m.message_id,
            )
            try:
                pipeline_getter().submit(job)
            except QueueFullError:
                return await m.answer("Queue is full, please try again later.")
            await m.answer(f"✅ Queued: {url}")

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
            )

    return upload


def make_error_notifier(bot: Bot):
    async def notify(job: Job, err: str) -> None:
        await bot.send_message(job.chat_id, f"❌ Failed: {job.url}\n{err[:500]}")

    return notify
