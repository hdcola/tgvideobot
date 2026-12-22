import logging
from pathlib import Path

from tgvideobot.config import Settings
from tgvideobot.downloaders import build_registry
from tgvideobot.downloaders import ytdlp as mod
from tgvideobot.downloaders.ytdlp import YtDlpDownloader, YtDlpLogger, build_js_runtimes


def test_explicit_runtimes(monkeypatch):
    monkeypatch.setattr(mod.shutil, "which", lambda n: f"/bin/{n}")
    assert build_js_runtimes("node:/x/node, deno") == {
        "node": {"path": "/x/node"},
        "deno": {"path": "/bin/deno"},
    }


def test_autodetect(monkeypatch):
    monkeypatch.setattr(mod.shutil, "which", lambda n: "/bin/node" if n == "node" else None)
    assert build_js_runtimes("") == {"node": {"path": "/bin/node"}}
    monkeypatch.setattr(mod.shutil, "which", lambda n: None)
    assert build_js_runtimes(None) == {}


def test_build_opts(monkeypatch):
    monkeypatch.setattr(mod.shutil, "which", lambda n: "/bin/node" if n == "node" else None)
    d = YtDlpDownloader(retries=4, fragment_retries=7)
    o = d._build_opts(Path("/tmp/x"), lambda d: None)
    assert o["js_runtimes"] == {"node": {"path": "/bin/node"}}
    assert (o["retries"], o["fragment_retries"]) == (4, 7)
    assert o["no_warnings"] is False and isinstance(o["logger"], YtDlpLogger)


def test_no_runtime_omits_key(monkeypatch):
    monkeypatch.setattr(mod.shutil, "which", lambda n: None)
    o = YtDlpDownloader()._build_opts(Path("/tmp/x"), lambda d: None)
    assert "js_runtimes" not in o


def test_logger_forwards(caplog):
    lg = YtDlpLogger()
    with caplog.at_level(logging.DEBUG, logger=mod.logger.name):
        lg.warning("no JS runtime")
        lg.error("HTTP Error 403")
    levels = {(r.levelno, r.getMessage()) for r in caplog.records}
    assert (logging.WARNING, "yt-dlp: no JS runtime") in levels
    assert (logging.ERROR, "yt-dlp: HTTP Error 403") in levels


def test_settings_defaults_and_registry(monkeypatch):
    for k in list(__import__("os").environ):
        if k in Settings.model_fields:
            monkeypatch.delenv(k)
    s = Settings(_env_file=None)
    assert s.YTDLP_JS_RUNTIMES is None and s.YTDLP_RETRIES == 3 and s.YTDLP_FRAGMENT_RETRIES == 5
    monkeypatch.setenv("YTDLP_JS_RUNTIMES", "node:/n")
    s = Settings(_env_file=None)
    reg = build_registry(s)
    yt = [d for d in reg._downloaders if isinstance(d, YtDlpDownloader)]
    assert yt
    for d in yt:
        assert d.js_runtimes == {"node": {"path": "/n"}}


def _patch_ydl(monkeypatch, info):
    import sys
    import types

    calls = []

    class FakeYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True):
            calls.append(download)
            return info

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=FakeYDL))
    return calls


async def test_precheck_single_stream_too_large(monkeypatch, tmp_path):
    import pytest

    from tgvideobot.models import FileTooLargeError

    calls = _patch_ydl(monkeypatch, {"title": "T", "filesize_approx": 60 * 2**20})
    with pytest.raises(FileTooLargeError) as ei:
        await YtDlpDownloader().download("http://x", tmp_path, max_file_bytes=50 * 2**20)
    assert calls == [False] and ei.value.is_estimate and ei.value.title == "T"


async def test_precheck_merged_formats_sum(monkeypatch, tmp_path):
    import pytest

    from tgvideobot.models import FileTooLargeError

    info = {"requested_formats": [{"filesize": 40 * 2**20}, {"filesize_approx": 20 * 2**20}]}
    calls = _patch_ydl(monkeypatch, info)
    with pytest.raises(FileTooLargeError):
        await YtDlpDownloader().download("http://x", tmp_path, max_file_bytes=50 * 2**20)
    assert calls == [False]


async def test_precheck_unknown_size_proceeds(monkeypatch, tmp_path):
    (tmp_path / "abc.mp4").write_bytes(b"x")
    calls = _patch_ydl(monkeypatch, {"id": "abc", "title": "T"})
    r = await YtDlpDownloader().download("http://x", tmp_path, max_file_bytes=50 * 2**20)
    assert calls == [False, True] and r.items[0].path.name == "abc.mp4"
