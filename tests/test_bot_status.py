from unittest.mock import AsyncMock, MagicMock

from aiogram.exceptions import TelegramBadRequest

from tgvideobot.bot import make_error_notifier, make_stage_notifier
from tgvideobot.pipeline import Job


def bad_request(msg="message is not modified"):
    return TelegramBadRequest(method=MagicMock(), message=msg)


def mkbot():
    bot = MagicMock()
    bot.edit_message_text = AsyncMock()
    bot.delete_message = AsyncMock()
    bot.send_message = AsyncMock()
    return bot


def job():
    return Job(url="http://x", chat_id=5, reply_to=7, status_message_id=9)


async def test_stage_edits_then_deletes():
    bot = mkbot()
    cb = make_stage_notifier(bot)
    await cb(job(), "downloading")
    await cb(job(), "uploading")
    await cb(job(), "done")
    texts = [c.args[0] for c in bot.edit_message_text.call_args_list]
    assert "下载" in texts[0] and "上传" in texts[1]
    assert bot.edit_message_text.call_args.kwargs == {"chat_id": 5, "message_id": 9}
    bot.delete_message.assert_awaited_once_with(5, 9)


async def test_stage_swallows_bad_request():
    bot = mkbot()
    bot.edit_message_text.side_effect = bad_request()
    bot.delete_message.side_effect = bad_request("message to delete not found")
    cb = make_stage_notifier(bot)
    await cb(job(), "downloading")
    await cb(job(), "done")


async def test_stage_without_status_id_noop():
    bot = mkbot()
    await make_stage_notifier(bot)(Job(url="x"), "downloading")
    bot.edit_message_text.assert_not_called()


async def test_error_edits_in_place():
    bot = mkbot()
    await make_error_notifier(bot)(job(), "boom")
    bot.edit_message_text.assert_awaited_once()
    assert "boom" in bot.edit_message_text.call_args.args[0]
    bot.send_message.assert_not_called()


async def test_error_falls_back_to_reply():
    bot = mkbot()
    bot.edit_message_text.side_effect = bad_request("message to edit not found")
    await make_error_notifier(bot)(job(), "boom")
    bot.send_message.assert_awaited_once()
    assert bot.send_message.call_args.kwargs["reply_to_message_id"] == 7


async def test_oversize_friendly_prefix():
    bot = mkbot()
    await make_error_notifier(bot)(job(), "视频实际大小 60 MiB，超过当前上限 50 MiB")
    text = bot.edit_message_text.call_args.args[0]
    assert text.startswith("⚠️") and "Failed" not in text
