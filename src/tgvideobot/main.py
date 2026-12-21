from __future__ import annotations

import asyncio
import logging

from aiogram import Dispatcher

from .bot import build_router, create_bot, make_error_notifier, make_uploader
from .config import Settings
from .downloaders import build_registry
from .pipeline import Pipeline


async def amain() -> None:
    s = Settings()
    bot = create_bot(s)
    pipeline = Pipeline(
        registry=build_registry(s),
        uploader=make_uploader(bot),
        download_dir=s.DOWNLOAD_DIR,
        download_concurrency=s.DOWNLOAD_CONCURRENCY,
        upload_concurrency=s.UPLOAD_CONCURRENCY,
        max_queue_size=s.MAX_QUEUE_SIZE,
        cleanup_after_upload=s.CLEANUP_AFTER_UPLOAD,
        on_error=make_error_notifier(bot),
    )
    dp = Dispatcher()
    dp.include_router(build_router(s, lambda: pipeline))
    await pipeline.start()
    try:
        await dp.start_polling(bot)
    finally:
        await pipeline.stop()
        await bot.session.close()


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(amain())


if __name__ == "__main__":
    run()
