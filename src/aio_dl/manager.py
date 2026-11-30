"""Central asynchronous DownloadManager orchestrating tasks, concurrency, events, and persistence."""

from __future__ import annotations

import asyncio
import base64
import shutil
from pathlib import Path
from typing import Optional

import aiohttp

from aio_dl.engines.base import (
    DownloadCancelledError,
    DownloadPausedError,
    WaitingSelectionError,
)
from aio_dl.events import EventBus
from aio_dl.models import (
    DownloadOptions,
    DownloadStatus,
    DownloadTask,
    GlobalStats,
    SelectableFile,
)
from aio_dl.router import EngineRouter
from aio_dl.selector import FileSelector
from aio_dl.storage import SessionStore


class TaskNotFoundError(KeyError):
    """Raised when a referenced task_id does not exist."""


class DownloadManager:
    """Async download manager supporting all engines, universal file selection, pause/resume, and events."""

    def __init__(
        self,
        max_concurrent: int = 5,
        session_path: Optional[Path | str] = None,
        persist_session: bool = False,
        aria2_bin: Optional[str] = None,
    ) -> None:
        self.max_concurrent = max(1, max_concurrent)
        self.semaphore = asyncio.Semaphore(self.max_concurrent)
        self.events = EventBus()
        self.router = EngineRouter(aria2_bin=aria2_bin)
        self.store = SessionStore(session_path) if persist_session else None
        self._tasks: dict[str, DownloadTask] = {}
        self._futures: dict[str, asyncio.Task[None]] = {}
        self._http_session: Optional[aiohttp.ClientSession] = None
        self._closed = False

    async def __aenter__(self) -> DownloadManager:
        await self.start()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.close()

    async def start(self) -> None:
        """Initialize the shared aiohttp ClientSession and restore any saved tasks."""
        if self._http_session is None or self._http_session.closed:
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=300)
            connector = aiohttp.TCPConnector(limit=128)
            self._http_session = aiohttp.ClientSession(timeout=timeout, connector=connector)

        if self.store is not None and not self._tasks:
            saved = await self.store.load()
            for task in saved:
                if task.status in (DownloadStatus.DOWNLOADING, DownloadStatus.RESOLVING, DownloadStatus.QUEUED):
                    task.status = DownloadStatus.PAUSED
                self._tasks[task.task_id] = task

    def _require_session(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=300)
            self._http_session = aiohttp.ClientSession(timeout=timeout)
        return self._http_session

    async def _persist(self) -> None:
        if self.store is not None:
            await self.store.save(list(self._tasks.values()))

    async def inspect(
        self,
        target: str,
        options: Optional[DownloadOptions] = None,
    ) -> list[SelectableFile]:
        """Inspect a URL, magnet, or .torrent without starting a download."""
        await self.start()
        opts = options or DownloadOptions()
        engine = self.router.resolve_engine(target, opts.engine_override)
        return await engine.inspect(target, self._require_session(), opts)

    async def add(
        self,
        url: str,
        options: Optional[DownloadOptions] = None,
    ) -> DownloadTask:
        """Enqueue a new download task and schedule it asynchronously."""
        await self.start()
        opts = options or DownloadOptions()
        engine = self.router.resolve_engine(url, opts.engine_override)

        task = DownloadTask(
            url=url,
            name=opts.filename or "",
            source_type=engine.source_type,
            status=DownloadStatus.QUEUED,
            options=opts,
        )
        self._tasks[task.task_id] = task
        await self.events.emit("dl.on_added", task)
        await self._persist()
        self._schedule_task(task)
        return task

    async def add_many(
        self,
        urls: list[str],
        options: Optional[DownloadOptions] = None,
    ) -> list[DownloadTask]:
        """Enqueue multiple targets sharing options."""
        tasks: list[DownloadTask] = []
        for url in urls:
            opts = options.model_copy(deep=True) if options else DownloadOptions()
            tasks.append(await self.add(url, opts))
        return tasks

    async def add_torrent(
        self,
        torrent_data_or_path: str,
        options: Optional[DownloadOptions] = None,
    ) -> DownloadTask:
        """Add a torrent from a local .torrent path or base64-encoded .torrent bytes."""
        opts = (options or DownloadOptions()).model_copy(update={"engine_override": None})
        candidate = Path(torrent_data_or_path)
        if candidate.exists():
            return await self.add(str(candidate), opts)

        # Otherwise treat as base64-encoded .torrent content and materialize in output_dir
        raw = base64.b64decode(torrent_data_or_path)
        out_dir = Path(opts.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        tmp_torrent = out_dir / f".upload_{id(raw)}.torrent"
        tmp_torrent.write_bytes(raw)
        return await self.add(str(tmp_torrent), opts)

    def _schedule_task(self, task: DownloadTask) -> None:
        existing = self._futures.get(task.task_id)
        if existing and not existing.done():
            return
        self._futures[task.task_id] = asyncio.create_task(self._run_task(task))

    async def _run_task(self, task: DownloadTask) -> None:
        engine = self.router.get_engine_by_source(task.source_type)
        session = self._require_session()

        async def _on_progress(updated: DownloadTask) -> None:
            await self.events.emit("dl.on_progress", updated)

        try:
            async with self.semaphore:
                prev_status = task.status
                await engine.resume(task)
                output_path = await engine.download(task, session, _on_progress)
                task.output_path = str(output_path)
                task.status = DownloadStatus.COMPLETED
                task.speed_bps = 0.0
                task.eta_seconds = 0.0
                task.connections = 0
                task.touch()
                if prev_status != task.status:
                    await self.events.emit("dl.on_state_change", task)
                await self.events.emit("dl.on_complete", task)
        except WaitingSelectionError:
            task.status = DownloadStatus.WAITING_SELECTION
            task.speed_bps = 0.0
            task.touch()
            await self.events.emit("dl.on_state_change", task)
        except DownloadPausedError:
            task.status = DownloadStatus.PAUSED
            task.speed_bps = 0.0
            task.connections = 0
            task.touch()
            await self.events.emit("dl.on_state_change", task)
        except DownloadCancelledError:
            task.status = DownloadStatus.CANCELLED
            task.speed_bps = 0.0
            task.connections = 0
            task.touch()
            await self.events.emit("dl.on_state_change", task)
        except Exception as exc:
            task.status = DownloadStatus.FAILED
            task.error = str(exc)
            task.speed_bps = 0.0
            task.connections = 0
            task.touch()
            await self.events.emit("dl.on_state_change", task)
            await self.events.emit("dl.on_error", task)
        finally:
            await self._persist()

    def get(self, task_id: str) -> DownloadTask:
        """Retrieve a task by ID or raise TaskNotFoundError."""
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskNotFoundError(f"Task not found: {task_id}")
        return task

    def list(self, status: Optional[DownloadStatus] = None) -> list[DownloadTask]:
        """List all tasks, optionally filtered by DownloadStatus."""
        tasks = list(self._tasks.values())
        if status is not None:
            tasks = [t for t in tasks if t.status == status]
        return tasks

    def get_files(self, task_id: str) -> list[SelectableFile]:
        """Return the SelectableFile list for an existing task."""
        return self.get(task_id).files

    async def select_files(
        self,
        task_id: str,
        select_files: Optional[str] = None,
        include_pattern: Optional[str] = None,
        exclude_pattern: Optional[str] = None,
        resume_if_waiting: bool = True,
    ) -> DownloadTask:
        """Update selected files on a task and optionally start/resume transfer."""
        task = self.get(task_id)
        task.options.select_files = select_files
        task.options.include_pattern = include_pattern
        task.options.exclude_pattern = exclude_pattern
        task.metadata["selection_confirmed"] = True

        if task.files:
            # Reset all to True before applying new rules if no filter given
            for f in task.files:
                f.selected = True
            FileSelector.apply_selection(task.files, task.options)

        task.touch()
        await self._persist()
        await self.events.emit("dl.on_state_change", task)

        if resume_if_waiting and task.status in (
            DownloadStatus.WAITING_SELECTION,
            DownloadStatus.PAUSED,
        ):
            await self.resume(task_id)
        return task

    async def pause(self, task_id: str) -> DownloadTask:
        """Pause an active or queued download."""
        task = self.get(task_id)
        engine = self.router.get_engine_by_source(task.source_type)
        await engine.pause(task)
        if task.status == DownloadStatus.QUEUED:
            fut = self._futures.get(task_id)
            if fut and not fut.done():
                fut.cancel()
            task.status = DownloadStatus.PAUSED
            task.touch()
            await self.events.emit("dl.on_state_change", task)
        else:
            fut = self._futures.get(task_id)
            if fut:
                try:
                    await fut
                except asyncio.CancelledError:
                    pass
        await self._persist()
        return task

    async def resume(self, task_id: str) -> DownloadTask:
        """Resume a paused or waiting-selection download."""
        task = self.get(task_id)
        if task.status not in (
            DownloadStatus.PAUSED,
            DownloadStatus.WAITING_SELECTION,
            DownloadStatus.FAILED,
        ):
            return task
        task.error = None
        task.status = DownloadStatus.QUEUED
        task.touch()
        await self.events.emit("dl.on_state_change", task)
        self._schedule_task(task)
        await self._persist()
        return task

    async def cancel(self, task_id: str, delete_files: bool = False) -> DownloadTask:
        """Cancel an active or queued download."""
        task = self.get(task_id)
        engine = self.router.get_engine_by_source(task.source_type)
        await engine.cancel(task)
        fut = self._futures.get(task_id)
        if fut and not fut.done():
            try:
                await fut
            except asyncio.CancelledError:
                pass
        task.status = DownloadStatus.CANCELLED
        task.speed_bps = 0.0
        task.connections = 0
        task.touch()
        if delete_files and task.output_path:
            self._delete_path(Path(task.output_path))
        await self.events.emit("dl.on_state_change", task)
        await self._persist()
        return task

    async def remove(self, task_id: str, delete_files: bool = False) -> bool:
        """Cancel if running and remove task from manager state."""
        task = self.get(task_id)
        if task.status in (DownloadStatus.DOWNLOADING, DownloadStatus.RESOLVING, DownloadStatus.QUEUED):
            await self.cancel(task_id, delete_files=delete_files)
        elif delete_files and task.output_path:
            self._delete_path(Path(task.output_path))
        self._tasks.pop(task_id, None)
        self._futures.pop(task_id, None)
        await self._persist()
        return True

    @staticmethod
    def _delete_path(path: Path) -> None:
        if path.is_file():
            path.unlink(missing_ok=True)
            part = path.with_name(f"{path.name}.part")
            meta = path.with_name(f"{path.name}.part.aio.json")
            part.unlink(missing_ok=True)
            meta.unlink(missing_ok=True)
        elif path.is_dir():
            shutil.rmtree(path, ignore_errors=True)

    def stats(self) -> GlobalStats:
        """Compute aggregate download statistics."""
        s = GlobalStats()
        for task in self._tasks.values():
            s.total_downloaded_bytes += task.downloaded_bytes
            if task.status in (DownloadStatus.DOWNLOADING, DownloadStatus.RESOLVING, DownloadStatus.SEEDING):
                s.active_count += 1
                s.total_speed_bps += task.speed_bps
            elif task.status == DownloadStatus.QUEUED:
                s.queued_count += 1
            elif task.status == DownloadStatus.PAUSED:
                s.paused_count += 1
            elif task.status == DownloadStatus.WAITING_SELECTION:
                s.waiting_selection_count += 1
            elif task.status == DownloadStatus.COMPLETED:
                s.completed_count += 1
            elif task.status == DownloadStatus.FAILED:
                s.failed_count += 1
            elif task.status == DownloadStatus.CANCELLED:
                s.cancelled_count += 1
        return s

    async def wait(self, task_id: str) -> DownloadTask:
        """Wait for a single task's execution coroutine to finish (or pause)."""
        fut = self._futures.get(task_id)
        if fut:
            await fut
        return self.get(task_id)

    async def wait_all(self) -> list[DownloadTask]:
        """Wait for all scheduled tasks to finish."""
        while True:
            pending = [f for f in self._futures.values() if not f.done()]
            if not pending:
                break
            await asyncio.gather(*pending, return_exceptions=True)
        return list(self._tasks.values())

    async def close(self) -> None:
        """Cancel active tasks cleanly, close engines, and close HTTP session."""
        if self._closed:
            return
        self._closed = True
        for fut in list(self._futures.values()):
            if not fut.done():
                fut.cancel()
        if self._futures:
            await asyncio.gather(*self._futures.values(), return_exceptions=True)
        await self.router.close()
        if self._http_session and not self._http_session.closed:
            await self._http_session.close()
        await self._persist()
