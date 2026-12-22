import pytest


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path, monkeypatch):
    """Run every test in an empty cwd so a local .env / data/ is never picked up."""
    monkeypatch.chdir(tmp_path)
    from tgvideobot.config import Settings

    for k in Settings.model_fields:
        monkeypatch.delenv(k, raising=False)
        monkeypatch.delenv(k.upper(), raising=False)
