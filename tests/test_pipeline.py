import asyncio
from pathlib import Path

import pytest

from tgvideobot.models import MediaItem, MediaResult
from tgvideobot.pipeline import Job, Pipeline, QueueFullError


class Reg:
    def __init__(self, delay=0.05):
        self.delay, self.cur, self.peak = delay, 0, 0

    async def download(self, url, out_dir, progress_cb=None):
        self.cur += 1
        self.peak = max(self.peak, self.cur)
        await asyncio.sleep(self.delay)
        out_dir.mkdir(parents=True, exist_ok=True)
        p = out_dir / "v.mp4"
        p.write_bytes(b"x")
        self.cur -= 1
        return MediaResult(items=[MediaItem(path=p)], source="fake")


class Up:
    def __init__(self, delay=0.05):
        self.delay, self.cur, self.peak, self.n = delay, 0, 0, 0

    async def __call__(self, job, result):
        self.cur += 1
        self.peak = max(self.peak, self.cur)
        assert result.items[0].path.exists()
        await asyncio.sleep(self.delay)
        self.cur -= 1
        self.n += 1


async def wait_done(up, n):
    for _ in range(200):
        if up.n >= n:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timeout")


async def test_concurrency_limits_and_cleanup(tmp_path):
    reg, up = Reg(), Up()
    p = Pipeline(reg, up, tmp_path, download_concurrency=2, upload_concurrency=1, max_queue_size=10)
    await p.start()
    for i in range(6):
        p.submit(Job(url=f"http://x/{i}"))
    await wait_done(up, 6)
    await asyncio.sleep(0.05)
    await p.stop()
    assert reg.peak == 2 and up.peak == 1
    assert list(tmp_path.iterdir()) == []


async def test_no_cleanup_when_disabled(tmp_path):
    reg, up = Reg(0), Up(0)
    p = Pipeline(reg, up, tmp_path, cleanup_after_upload=False)
    await p.start()
    p.submit(Job(url="http://x"))
    await wait_done(up, 1)
    await p.stop()
    assert len(list(tmp_path.iterdir())) == 1


async def test_queue_full_rejected(tmp_path):
    p = Pipeline(Reg(), Up(), tmp_path, max_queue_size=2)  # not started
    p.submit(Job(url="a"))
    p.submit(Job(url="b"))
    with pytest.raises(QueueFullError):
        p.submit(Job(url="c"))
    assert p.get_stats()["queued_downloads"] == 2


async def test_cleanup_and_notify_on_upload_failure(tmp_path):
    errs = []

    async def bad_up(job, result):
        raise RuntimeError("nope")

    async def on_err(job, msg):
        errs.append(msg)

    p = Pipeline(Reg(0), bad_up, tmp_path, on_error=on_err)
    await p.start()
    p.submit(Job(url="a"))
    for _ in range(100):
        if errs:
            break
        await asyncio.sleep(0.02)
    await p.stop()
    assert errs == ["nope"] and list(tmp_path.iterdir()) == []


async def test_stats(tmp_path):
    p = Pipeline(Reg(), Up(), tmp_path, download_concurrency=3, upload_concurrency=4)
    s = p.get_stats()
    assert s["download_concurrency"] == 3 and s["upload_concurrency"] == 4
    assert s["active_downloads"] == 0


async def test_oversize_after_download_skips_upload(tmp_path):
    from tgvideobot.models import FileTooLargeError

    class BigReg(Reg):
        async def download(self, url, out_dir, progress_cb=None, max_file_bytes=None):
            out_dir.mkdir(parents=True, exist_ok=True)
            p = out_dir / "v.mp4"
            p.write_bytes(b"x" * 2048)
            return MediaResult(items=[MediaItem(path=p)], source="fake")

    errs, up = [], Up(0)

    async def on_err(job, msg):
        errs.append(msg)

    p = Pipeline(BigReg(), up, tmp_path, on_error=on_err, max_upload_bytes=1024, large_file_hint="HINT")
    await p.start()
    p.submit(Job(url="a"))
    for _ in range(100):
        if errs:
            break
        await asyncio.sleep(0.02)
    await p.stop()
    assert up.n == 0 and list(tmp_path.iterdir()) == []
    assert "视频实际大小" in errs[0] and "跳过上传" in errs[0] and errs[0].endswith("HINT")


async def test_stage_callbacks_order_and_status_id(tmp_path):
    stages = []

    async def on_stage(job, stage):
        stages.append((job.status_message_id, stage))

    up = Up(0)
    p = Pipeline(Reg(0), up, tmp_path, on_stage=on_stage)
    await p.start()
    p.submit(Job(url="a", status_message_id=42))
    await wait_done(up, 1)
    await asyncio.sleep(0.05)
    await p.stop()
    assert stages == [(42, "downloading"), (42, "uploading"), (42, "done")]


async def test_stage_error_no_done(tmp_path):
    stages, errs = [], []

    async def bad_up(job, result):
        raise RuntimeError("nope")

    async def on_stage(job, stage):
        stages.append(stage)
        raise RuntimeError("callback boom")  # must not break the job

    async def on_err(job, msg):
        errs.append(msg)

    p = Pipeline(Reg(0), bad_up, tmp_path, on_error=on_err, on_stage=on_stage)
    await p.start()
    p.submit(Job(url="a", status_message_id=1))
    for _ in range(100):
        if errs:
            break
        await asyncio.sleep(0.02)
    await p.stop()
    assert stages == ["downloading", "uploading"] and errs == ["nope"]
