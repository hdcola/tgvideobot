from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal, Optional

from pydantic import field_validator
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
    DOUYIN_BACKEND: Literal["local", "api"] = "local"
    DOUYIN_API_URL: Optional[str] = None
    DOUYIN_API_KEY: Optional[str] = None

    @field_validator("ALLOWED_USER_IDS", "ALLOWED_CHAT_IDS", mode="before")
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

    @property
    def effective_max_upload_mb(self) -> float:
        if self.MAX_UPLOAD_SIZE_MB is not None:
            return self.MAX_UPLOAD_SIZE_MB
        return 2000 if self.BOT_API_LOCAL_MODE else 50

    @property
    def effective_max_upload_bytes(self) -> int:
        return int(self.effective_max_upload_mb * 1024 * 1024)

    def is_allowed(self, user_id: int | None, chat_id: int | None = None) -> bool:
        """Both whitelists empty -> allow all; otherwise user OR chat must match."""
        if not self.ALLOWED_USER_IDS and not self.ALLOWED_CHAT_IDS:
            return True
        return (user_id is not None and user_id in self.ALLOWED_USER_IDS) or (
            chat_id is not None and chat_id in self.ALLOWED_CHAT_IDS
        )
