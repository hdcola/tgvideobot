from pathlib import Path

from tgvideobot.config import Settings
from tgvideobot.downloaders import build_registry


def mk(monkeypatch, **env):
    for k in list(__import__("os").environ):
        if k in Settings.model_fields:
            monkeypatch.delenv(k)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return Settings(_env_file=None)


def test_defaults(monkeypatch):
    s = mk(monkeypatch, BOT_TOKEN="t")
    assert s.BOT_API_BASE_URL is None and s.BOT_API_LOCAL_MODE is False
    assert s.ALLOWED_USER_IDS == [] and s.is_allowed(1)
    assert s.DOWNLOAD_DIR == Path("./data/downloads").resolve()
    assert (s.DOWNLOAD_CONCURRENCY, s.UPLOAD_CONCURRENCY, s.MAX_QUEUE_SIZE) == (2, 2, 100)
    assert s.CLEANUP_AFTER_UPLOAD is True and s.YTDLP_COOKIES_FILE is None
    assert s.DOUYIN_BACKEND == "local" and s.DOUYIN_API_URL is None


def test_allowed_ids_and_overrides(monkeypatch):
    s = mk(monkeypatch, ALLOWED_USER_IDS="1, 2,3", BOT_API_LOCAL_MODE="true",
           DOUYIN_BACKEND="api", DOUYIN_API_URL="http://a")
    assert s.ALLOWED_USER_IDS == [1, 2, 3]
    assert s.is_allowed(2) and not s.is_allowed(9)
    assert s.BOT_API_LOCAL_MODE is True
    names = [d.name for d in build_registry(s).candidates("https://v.douyin.com/x")]
    assert names == ["douyin-api", "douyin-local", "yt-dlp"]


def test_json_list_ids(monkeypatch):
    assert mk(monkeypatch, ALLOWED_USER_IDS="[5,6]").ALLOWED_USER_IDS == [5, 6]


def test_max_upload_defaults(monkeypatch):
    s = mk(monkeypatch, BOT_TOKEN="t")
    assert s.effective_max_upload_mb == 50 and s.effective_max_upload_bytes == 50 * 1024 * 1024
    s = mk(monkeypatch, BOT_API_LOCAL_MODE="true")
    assert s.effective_max_upload_mb == 2000
    s = mk(monkeypatch, BOT_API_LOCAL_MODE="true", MAX_UPLOAD_SIZE_MB="100")
    assert s.effective_max_upload_bytes == 100 * 1024 * 1024
    assert mk(monkeypatch, MAX_UPLOAD_SIZE_MB="").effective_max_upload_mb == 50
