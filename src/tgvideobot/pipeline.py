from __future__ import annotations

import asyncio
import itertools
import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from .downloaders.base import DownloaderRegistry
from .models import FileTooLargeError, MediaResult, NoFallbackDownloadError

log = logging.getLogger(__name__)

Uploader = Callable[["Job", MediaResult], Awaitable[None]]
Notifier = Callable[["Job", str], Awaitable[None]]
# Stage callback: stage is one of "downloading", "uploading", "done".
StageCallback = Callable[["Job", str], Awaitable[None]]


class QueueFullError(Exception):
    pass


@dataclass
class Job:
    url: str
    chat_id: int = 0
    user_id: int = 0
    reply_to: Optional[int] = None
    status_message_id: Optional[int] = None
    message_thread_id: Optional[int] = None
    id: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


class Pipeline:
    def __init__(
        self,
        registry: DownloaderRegistry,
        uploader: Uploader,
        download_dir: Path,
        download_concurrency: int = 2,
        upload_concurrency: int = 2,
        max_queue_size: int = 100,
        cleanup_after_upload: bool = True,
        on_error: Optional[Notifier] = None,
        max_upload_bytes: Optional[int] = None,
        large_file_hint: str = "",
        on_stage: Optional[StageCallback] = None,
    ):
        self.on_stage = on_stage
        self.registry = registry
        self.uploader = uploader
        self.download_dir = Path(download_dir)
        self.download_concurrency = download_concurrency
        self.upload_concurrency = upload_concurrency
        self.max_queue_size = max_queue_size
        self.cleanup_after_upload = cleanup_after_upload
        self.on_error = on_error
        self.max_upload_bytes = max_upload_bytes
        self.large_file_hint = large_file_hint
        self._dq: asyncio.Queue = asyncio.Queue(maxsize=max_queue_size)
        self._uq: asyncio.Queue = asyncio.Queue(maxsize=max_queue_size)
        self._tasks: list[asyncio.Task] = []
        self._ids = itertools.count(1)
        self.active_downloads = 0
        self.active_uploads = 0

    def _job_dir(self, job: Job) -> Path:
        return self.download_dir / f"job_{job.id}"

    def _cleanup(self, job: Job) -> None:
        if self.cleanup_after_upload:
            shutil.rmtree(self._job_dir(job), ignore_errors=True)

    async def start(self) -> None:
        if self._tasks:
            return
        self.download_dir.mkdir(parents=True, exist_ok=True)
        for _ in range(self.download_concurrency):
            self._tasks.append(asyncio.create_task(self._download_worker()))
        for _ in range(self.upload_concurrency):
            self._tasks.append(asyncio.create_task(self._upload_worker()))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def submit(self, job: Job) -> Job:
        """Enqueue a job; raises QueueFullError when the download queue is full."""
        job.id = next(self._ids)
        try:
            self._dq.put_nowait(job)
        except asyncio.QueueFull:
            raise QueueFullError("download queue is full") from None
        return job

    def get_stats(self) -> dict[str, int]:
        return {
            "active_downloads": self.active_downloads,
            "active_uploads": self.active_uploads,
            "queued_downloads": self._dq.qsize(),
            "queued_uploads": self._uq.qsize(),
            "download_concurrency": self.download_concurrency,
            "upload_concurrency": self.upload_concurrency,
        }

    async def _stage(self, job: Job, stage: str) -> None:
        if not self.on_stage:
            return
        try:
            await self.on_stage(job, stage)
        except Exception:
            log.exception("on_stage callback failed (job %s, stage %s)", job.id, stage)

    async def _fail(self, job: Job, err: Exception) -> None:
        msg = str(err)
        if isinstance(err, FileTooLargeError):
            log.warning("Job %s skipped: %s", job.id, err)
            if self.large_file_hint:
                msg = f"{msg}\n{self.large_file_hint}"
        elif isinstance(err, NoFallbackDownloadError):
            log.warning("Job %s unavailable: %s", job.id, err)
        else:
            log.error("Job %s failed: %s", job.id, err)
        self._cleanup(job)
        if self.on_error:
            try:
                await self.on_error(job, msg)
            except Exception:
                log.exception("on_error callback failed")

    def _check_sizes(self, result: MediaResult) -> None:
        for item in result.items:
            size = item.path.stat().st_size
            if size > self.max_upload_bytes:
                raise FileTooLargeError(size, self.max_upload_bytes, title=result.title)

    async def _download_worker(self) -> None:
        while True:
            job: Job = await self._dq.get()
            self.active_downloads += 1
            try:
                await self._stage(job, "downloading")
                if self.max_upload_bytes:
                    result = await self.registry.download(
                        job.url, self._job_dir(job), max_file_bytes=self.max_upload_bytes
                    )
                    self._check_sizes(result)
                else:
                    result = await self.registry.download(job.url, self._job_dir(job))
                await self._uq.put((job, result))
            except asyncio.CancelledError:
                self._cleanup(job)
                raise
            except Exception as e:
                await self._fail(job, e)
            finally:
                self.active_downloads -= 1
                self._dq.task_done()

    async def _upload_worker(self) -> None:
        while True:
            job, result = await self._uq.get()
            self.active_uploads += 1
            try:
                await self._stage(job, "uploading")
                await self.uploader(job, result)
                self._cleanup(job)
                await self._stage(job, "done")
            except asyncio.CancelledError:
                self._cleanup(job)
                raise
            except Exception as e:
                await self._fail(job, e)
            finally:
                self.active_uploads -= 1
                self._uq.task_done()
