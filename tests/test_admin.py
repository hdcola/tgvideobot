from unittest.mock import AsyncMock, MagicMock

import pytest

from tgvideobot.bot import build_router
from tgvideobot.chat_store import ChatStore
from tgvideobot.config import Settings


def mk(monkeypatch, tmp_path, **env):
    for k in list(__import__("os").environ):
        if k in Settings.model_fields:
            monkeypatch.delenv(k)
    env.setdefault("ALLOWED_CHATS_FILE", str(tmp_path / "chats.json"))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return Settings(_env_file=None)


def handler(s, name):
    r = build_router(s, lambda: None)
    return next(h.callback for h in r.message.handlers if h.callback.__name__ == name)


def msg(user=1, chat=-100, ctype="supergroup", thread=None, is_bot=False):
    m = MagicMock()
    m.from_user = MagicMock(id=user, is_bot=is_bot)
    m.chat.id, m.chat.type = chat, ctype
    m.message_thread_id = thread
    m.answer = AsyncMock()
    return m


def cmd(args=None):
    return MagicMock(args=args)


def text(m):
    return m.answer.call_args.args[0]


def test_effective_admin(monkeypatch, tmp_path):
    assert mk(monkeypatch, tmp_path).effective_admin_user_ids == []
    assert mk(monkeypatch, tmp_path, ALLOWED_USER_IDS="1,2").effective_admin_user_ids == [1, 2]
    s = mk(monkeypatch, tmp_path, ALLOWED_USER_IDS="1,2", ADMIN_USER_IDS="[9]")
    assert s.effective_admin_user_ids == [9]


def test_store_persistence(tmp_path):
    p = tmp_path / "sub" / "c.json"
    st = ChatStore(p)
    assert len(st) == 0
    assert st.add(-5) and not st.add(-5)
    assert ChatStore(p).ids == {-5}
    assert st.remove(-5) and not st.remove(-5)
    assert ChatStore(p).ids == set()


def test_merged_auth(monkeypatch, tmp_path):
    s = mk(monkeypatch, tmp_path)
    assert s.is_allowed(1, -1)  # all empty -> public
    s.chat_store.add(-7)
    assert s.is_allowed(1, -7) and not s.is_allowed(1, -8)  # dynamic only makes it restricted
    s = mk(monkeypatch, tmp_path, ALLOWED_CHAT_IDS="-9", ALLOWED_USER_IDS="3")
    assert s.is_allowed(1, -7) and s.is_allowed(1, -9) and s.is_allowed(3, -1)
    assert not s.is_allowed(1, -1)


async def test_id_always_available(monkeypatch, tmp_path):
    s = mk(monkeypatch, tmp_path, ALLOWED_USER_IDS="99")
    m = msg(user=1, chat=-100, thread=5)
    await handler(s, "show_id")(m)
    t = text(m)
    assert "-100" in t and "user_id: 1" in t and "message_thread_id: 5" in t
    assert m.answer.call_args.kwargs["message_thread_id"] == 5
    m = msg(is_bot=True)
    await handler(s, "show_id")(m)
    m.answer.assert_not_called()


async def test_allow_disabled_without_admins(monkeypatch, tmp_path):
    s = mk(monkeypatch, tmp_path)
    m = msg(ctype="private")
    await handler(s, "allow")(m, cmd())
    assert "已禁用" in text(m)
    m = msg()
    await handler(s, "allow")(m, cmd())
    m.answer.assert_not_called()
    assert len(s.chat_store) == 0


async def test_allow_permissions(monkeypatch, tmp_path):
    s = mk(monkeypatch, tmp_path, ADMIN_USER_IDS="1")
    m = msg(user=2)
    await handler(s, "allow")(m, cmd())
    m.answer.assert_not_called()
    m = msg(user=2, ctype="private")
    await handler(s, "allow")(m, cmd())
    assert "无权限" in text(m) and len(s.chat_store) == 0


async def test_allow_disallow_flow(monkeypatch, tmp_path):
    s = mk(monkeypatch, tmp_path, ADMIN_USER_IDS="1")
    await handler(s, "allow")(msg(chat=-100), cmd())
    assert s.chat_store.ids == {-100}
    await handler(s, "allow")(msg(chat=1, ctype="private"), cmd("-1001234567890"))
    assert s.chat_store.ids == {-100, -1001234567890}
    assert ChatStore(s.ALLOWED_CHATS_FILE).ids == {-100, -1001234567890}
    await handler(s, "disallow")(msg(chat=1, ctype="private"), cmd("-1001234567890"))
    await handler(s, "disallow")(msg(chat=-100), cmd())
    assert s.chat_store.ids == set()
    m = msg(ctype="private")
    await handler(s, "allow")(m, cmd("abc"))
    assert "用法" in text(m)


async def test_disallow_static_chat(monkeypatch, tmp_path):
    s = mk(monkeypatch, tmp_path, ALLOWED_USER_IDS="1", ALLOWED_CHAT_IDS="-555")
    m = msg(chat=-555)
    await handler(s, "disallow")(m, cmd())
    assert "ALLOWED_CHAT_IDS" in text(m) and "重启" in text(m)
    assert s.is_allowed_chat(-555)
