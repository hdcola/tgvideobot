from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal, Optional

from pydantic import PrivateAttr, field_validator
from .chat_store import DynamicChatStore, DynamicUserStore
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    BOT_TOKEN: str = ""
    BOT_API_BASE_URL: Optional[str] = None
    BOT_API_LOCAL_MODE: bool = False
    # Upload size cap in MB; None = 2000 with Local Bot API Server, else 50 (official API)
    MAX_UPLOAD_SIZE_MB: Optional[float] = None
    ALLOWED_USER_IDS: Annotated[list[int], NoDecode] = []
    # Chat (group) whitelist; negative ids like -1001234567890 are supported
    ALLOWED_CHAT_IDS: Annotated[list[int], NoDecode] = []
    # Admins allowed to use /allow and /disallow; empty = fall back to ALLOWED_USER_IDS
    ADMIN_USER_IDS: Annotated[list[int], NoDecode] = []
    # JSON file with dynamically authorized chat ids (managed by /allow, /disallow)
    ALLOWED_CHATS_FILE: Path = Path("data/allowed_chats.json")
    # JSON file with dynamically authorized user ids (managed by /allowuser, /disallowuser)
    ALLOWED_USERS_FILE: Path = Path("data/allowed_users.json")
    # Extra domains (besides the built-in list) that are auto-downloaded
    EXTRA_SUPPORTED_DOMAINS: Annotated[list[str], NoDecode] = []
    DOWNLOAD_DIR: Path = Path("./data/downloads")
    DOWNLOAD_CONCURRENCY: int = 2
    UPLOAD_CONCURRENCY: int = 2
    MAX_QUEUE_SIZE: int = 100
    CLEANUP_AFTER_UPLOAD: bool = True
    YTDLP_COOKIES_FILE: Optional[str] = None
    YTDLP_JS_RUNTIMES: Optional[str] = None
    YTDLP_RETRIES: int = 3
    YTDLP_FRAGMENT_RETRIES: int = 5
    APPLE_MUSIC_YOUTUBE_FALLBACK: bool = True
    DOUYIN_BACKEND: Literal["local", "api"] = "local"
    DOUYIN_API_URL: Optional[str] = None
    DOUYIN_API_KEY: Optional[str] = None

    @field_validator("ALLOWED_USER_IDS", "ALLOWED_CHAT_IDS", "ADMIN_USER_IDS", mode="before")
    @classmethod
    def _parse_ids(cls, v):
        if v is None or v == "":
            return []
        if isinstance(v, int):
            return [v]
        if isinstance(v, str):
            s = v.strip()
            if s.startswith("["):
                import json

                return json.loads(s)
            return [int(x) for x in s.replace(";", ",").split(",") if x.strip()]
        return v

    @field_validator("EXTRA_SUPPORTED_DOMAINS", mode="before")
    @classmethod
    def _parse_domains(cls, v):
        if v is None or v == "":
            return []
        if isinstance(v, str):
            s = v.strip()
            if s.startswith("["):
                import json

                return json.loads(s)
            return [x.strip() for x in s.replace(";", ",").split(",") if x.strip()]
        return v

    @field_validator("BOT_API_BASE_URL", "YTDLP_COOKIES_FILE", "YTDLP_JS_RUNTIMES", "DOUYIN_API_URL", "DOUYIN_API_KEY", "MAX_UPLOAD_SIZE_MB", mode="before")
    @classmethod
    def _empty_to_none(cls, v):
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("DOWNLOAD_DIR", mode="after")
    @classmethod
    def _absolute_download_dir(cls, v: Path) -> Path:
        # Local Bot API Server reads uploads by path: it must be absolute.
        return v.expanduser().resolve()

    @property
    def effective_max_upload_mb(self) -> float:
        if self.MAX_UPLOAD_SIZE_MB is not None:
            return self.MAX_UPLOAD_SIZE_MB
        return 2000 if self.BOT_API_LOCAL_MODE else 50

    @property
    def effective_max_upload_bytes(self) -> int:
        return int(self.effective_max_upload_mb * 1024 * 1024)

    _chat_store: Optional[DynamicChatStore] = PrivateAttr(default=None)
    _user_store: Optional[DynamicUserStore] = PrivateAttr(default=None)

    @property
    def chat_store(self) -> DynamicChatStore:
        if self._chat_store is None:
            self._chat_store = DynamicChatStore(self.ALLOWED_CHATS_FILE)
        return self._chat_store

    @property
    def user_store(self) -> DynamicUserStore:
        if self._user_store is None:
            self._user_store = DynamicUserStore(self.ALLOWED_USERS_FILE)
        return self._user_store

    @property
    def effective_admin_user_ids(self) -> list[int]:
        # Admins only come from .env; dynamic users never become admins.
        return list(self.ADMIN_USER_IDS) if self.ADMIN_USER_IDS else list(self.ALLOWED_USER_IDS)

    @property
    def all_allowed_users(self) -> set[int]:
        return set(self.ALLOWED_USER_IDS) | self.user_store.ids

    @property
    def all_allowed_chats(self) -> set[int]:
        return set(self.ALLOWED_CHAT_IDS) | self.chat_store.ids

    def is_allowed_chat(self, chat_id: int | None) -> bool:
        return chat_id is not None and chat_id in self.all_allowed_chats

    def is_allowed(self, user_id: int | None, chat_id: int | None = None) -> bool:
        """Static+dynamic user and chat whitelists all empty -> allow all; otherwise user OR chat must match."""
        users, chats = self.all_allowed_users, self.all_allowed_chats
        if not users and not chats:
            return True
        return (user_id is not None and user_id in users) or (chat_id is not None and chat_id in chats)
