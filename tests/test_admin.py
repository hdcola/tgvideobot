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
    m.reply_to_message = None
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
    assert "chat_id: -100\n" in t  # short non-supergroup id stays plain
    assert 'user_id: <a href="tg://user?id=1">1</a>' in t and "message_thread_id: 5" in t
    assert m.answer.call_args.kwargs["parse_mode"] == "HTML"
    m = msg(user=1, chat=-1001234567890)
    await handler(s, "show_id")(m)
    assert '<a href="https://t.me/c/1234567890/1">-1001234567890</a>' in text(m)
    assert "message_thread_id" not in m.answer.call_args.kwargs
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


# ---- dynamic users / allowlist / help ----
from aiogram.types import MessageOriginHiddenUser, MessageOriginUser  # noqa: E402

from tgvideobot.chat_store import DynamicChatStore, DynamicUserStore  # noqa: E402


def mku(tmp_path, **env):
    return {"ALLOWED_USERS_FILE": str(tmp_path / "users.json"), **env}


def reply_msg(m, from_id=None, origin=None, is_bot=False):
    r = MagicMock()
    r.from_user = MagicMock(id=from_id, is_bot=is_bot) if from_id is not None else None
    r.forward_origin = origin
    m.reply_to_message = r
    return m


def origin_user(uid):
    o = MagicMock(spec=MessageOriginUser)
    o.sender_user = MagicMock(id=uid)
    return o


def test_user_store_persistence(tmp_path):
    p = tmp_path / "s" / "u.json"
    st = DynamicUserStore(p)
    assert st.add(5) and not st.add(5)
    assert DynamicUserStore(p).ids == {5}
    assert st.remove(5) and DynamicUserStore(p).ids == set()
    assert DynamicChatStore is ChatStore


def test_dynamic_user_auth_not_admin(monkeypatch, tmp_path):
    s = mk(monkeypatch, tmp_path, **mku(tmp_path, ALLOWED_USER_IDS="1"))
    assert not s.is_allowed(7, -1)
    s.user_store.add(7)
    assert s.is_allowed(7, -1)
    assert 7 not in s.effective_admin_user_ids
    assert s.all_allowed_users == {1, 7}
    # dynamic user alone restricts public mode
    s2 = mk(monkeypatch, tmp_path, **mku(tmp_path))
    assert s2.is_allowed(99, -1) is False and s2.is_allowed(7, -1)


async def test_allowuser_flows(monkeypatch, tmp_path):
    s = mk(monkeypatch, tmp_path, **mku(tmp_path, ADMIN_USER_IDS="1", ALLOWED_USER_IDS="50"))
    h, d = handler(s, "allowuser"), handler(s, "disallowuser")
    m = msg(user=1, ctype="private")
    await h(m, cmd("123"))
    assert s.user_store.ids == {123}
    m = msg(user=1)
    await h(reply_msg(m, from_id=124), cmd())
    assert 124 in s.user_store
    m = msg(user=1)
    await h(reply_msg(m, from_id=1, origin=origin_user(125)), cmd())
    assert 125 in s.user_store
    m = msg(user=1)
    await h(reply_msg(m, from_id=1, origin=MagicMock(spec=MessageOriginHiddenUser)), cmd())
    assert "转发隐私" in text(m)
    m = msg(user=1)
    await h(reply_msg(m, from_id=9, is_bot=True), cmd())
    assert "Bot" in text(m)
    m = msg(user=1)
    await h(m, cmd())
    assert "用法" in text(m)
    m = msg(user=1)
    await h(m, cmd("50"))
    assert "ALLOWED_USER_IDS" in text(m) and s.user_store.ids == {123, 124, 125}
    m = msg(user=1)
    await d(m, cmd("50"))
    assert "重启" in text(m)
    await d(reply_msg(msg(user=1), from_id=1, origin=origin_user(125)), cmd())
    await d(msg(user=1), cmd("124"))
    assert s.user_store.ids == {123}
    assert ChatStore(s.ALLOWED_CHATS_FILE).ids == set()
    assert DynamicUserStore(s.ALLOWED_USERS_FILE).ids == {123}


async def test_allowuser_permissions(monkeypatch, tmp_path):
    s = mk(monkeypatch, tmp_path, **mku(tmp_path, ADMIN_USER_IDS="1"))
    m = msg(user=2)
    await handler(s, "allowuser")(m, cmd("5"))
    m.answer.assert_not_called()
    m = msg(user=2, ctype="private")
    await handler(s, "allowuser")(m, cmd("5"))
    assert "无权限" in text(m) and len(s.user_store) == 0


async def test_id_shows_replied(monkeypatch, tmp_path):
    s = mk(monkeypatch, tmp_path, **mku(tmp_path))
    m = reply_msg(msg(), from_id=42)
    await handler(s, "show_id")(m)
    assert 'replied_user_id: <a href="tg://user?id=42">42</a>' in text(m)
    m = reply_msg(msg(), from_id=1, origin=origin_user(77))
    await handler(s, "show_id")(m)
    assert 'replied_user_id: <a href="tg://user?id=77">77</a>' in text(m)
    m = reply_msg(msg(), from_id=1, origin=MagicMock(spec=MessageOriginHiddenUser))
    await handler(s, "show_id")(m)
    assert "转发隐私" in text(m)


async def test_allowlist(monkeypatch, tmp_path):
    s = mk(monkeypatch, tmp_path, **mku(tmp_path, ADMIN_USER_IDS="1", ALLOWED_USER_IDS="50", ALLOWED_CHAT_IDS="-9"))
    s.user_store.add(7)
    s.chat_store.add(-7)
    m = msg(user=1)
    await handler(s, "allowlist")(m)
    t = text(m)
    assert "1" in t and "50" in t and "7" in t and "-9" in t and "-7" in t
    m = msg(user=2)
    await handler(s, "allowlist")(m)
    m.answer.assert_not_called()
    m = msg(user=2, ctype="private")
    await handler(s, "allowlist")(m)
    assert "无权限" in text(m)


async def test_help_tiers(monkeypatch, tmp_path):
    s = mk(monkeypatch, tmp_path, **mku(tmp_path, ADMIN_USER_IDS="1"))
    m = msg(user=2, thread=3)
    await handler(s, "help_cmd")(m)
    assert "/status" in text(m) and "/allowuser" not in text(m)
    assert "message_thread_id" not in m.answer.call_args.kwargs
    m = msg(user=1)
    await handler(s, "help_cmd")(m)
    assert "管理员命令" in text(m) and "/allowlist" in text(m) and "/disallowuser" in text(m)


# Regression: Message.answer/reply auto-fill message_thread_id in aiogram 3;
# passing it again raised "multiple values for keyword argument".
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,args",
    [
        ("allowuser", "123"),
        ("disallowuser", "123"),
        ("allow", None),
        ("disallow", None),
        ("allowlist", None),
        ("show_id", None),
        ("help_cmd", None),
    ],
)
async def test_no_duplicate_thread_id_in_shortcuts(monkeypatch, tmp_path, name, args):
    s = mk(
        monkeypatch,
        tmp_path,
        ALLOWED_USER_IDS="1",
        ALLOWED_USERS_FILE=str(tmp_path / "users.json"),
    )
    m = msg(user=1, thread=42)
    m.reply = AsyncMock()
    h = handler(s, name)
    if name in ("allowlist", "show_id", "help_cmd"):
        await h(m)
    else:
        await h(m, cmd(args))
    calls = m.answer.call_args_list + m.reply.call_args_list
    assert calls, "handler sent no reply"
    for c in calls:
        assert "message_thread_id" not in c.kwargs


def test_link_helpers():
    from tgvideobot.bot import _chat_link, _user_link

    assert _user_link(5) == '<a href="tg://user?id=5">5</a>'
    assert _chat_link(-1001234567890) == '<a href="https://t.me/c/1234567890/1">-1001234567890</a>'
    assert _chat_link(-100) == "-100" and _chat_link(-555) == "-555" and _chat_link(12) == "12"


async def test_admin_replies_use_html_links(monkeypatch, tmp_path):
    s = mk(monkeypatch, tmp_path, ALLOWED_USER_IDS="1", ALLOWED_CHAT_IDS="-1009876543210")
    m = msg(user=1)
    await handler(s, "allowuser")(m, cmd("123"))
    assert '<a href="tg://user?id=123">123</a>' in text(m)
    assert m.answer.call_args.kwargs["parse_mode"] == "HTML"
    await handler(s, "disallowuser")(m, cmd("123"))
    assert '<a href="tg://user?id=123">123</a>' in text(m)
    await handler(s, "allow")(m, cmd("-1001234567890"))
    assert 'href="https://t.me/c/1234567890/1"' in text(m)
    assert m.answer.call_args.kwargs["parse_mode"] == "HTML"
    await handler(s, "disallow")(m, cmd("-1001234567890"))
    assert 'href="https://t.me/c/1234567890/1"' in text(m)
    await handler(s, "allowuser")(m, cmd("abc"))
    assert m.answer.call_args.kwargs["parse_mode"] == "HTML"
    await handler(s, "allowuser")(m, cmd(None))
    assert "&lt;user_id&gt;" in text(m)
    await handler(s, "allowlist")(m)
    t = text(m)
    assert '<a href="tg://user?id=1">1</a>' in t
    assert 'href="https://t.me/c/9876543210/1"' in t
    assert m.answer.call_args.kwargs["parse_mode"] == "HTML"


async def test_html_fallback_to_plain(monkeypatch, tmp_path):
    from aiogram.exceptions import TelegramBadRequest

    s = mk(monkeypatch, tmp_path, ALLOWED_USER_IDS="1")
    m = msg(user=1)
    m.answer = AsyncMock(side_effect=[TelegramBadRequest(method=MagicMock(), message="bad"), None])
    await handler(s, "allowlist")(m)
    assert m.answer.call_count == 2
    plain = m.answer.call_args_list[1]
    assert "<a" not in plain.args[0] and "管理员: 1" in plain.args[0]
    assert "message_thread_id" not in plain.kwargs
