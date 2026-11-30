"""Base engine interfaces, lifecycle exceptions, and resolver base class."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

import aiohttp

from aio_dl.models import (
    DownloadOptions,
    DownloadStatus,
    DownloadTask,
    ResolvedItem,
    SelectableFile,
    SourceType,
)
from aio_dl.selector import FileSelector

if TYPE_CHECKING:
    from aio_dl.engines.http import HttpEngine

ProgressCallback = Callable[[DownloadTask], Awaitable[None]]


class DownloadPausedError(Exception):
    """Raised cooperatively when a task is paused."""


class DownloadCancelledError(Exception):
    """Raised cooperatively when a task is cancelled."""


class WaitingSelectionError(Exception):
    """Raised when a task pauses in WAITING_SELECTION for user file selection."""


class BaseEngine(ABC):
    """Abstract base class implemented by every download engine."""

    source_type: SourceType

    @classmethod
    @abstractmethod
    def can_handle(cls, target: str) -> bool:
        """Return True if this engine can handle the given target URL or path."""

    async def inspect(
        self,
        target: str,
        session: aiohttp.ClientSession,
        options: DownloadOptions,
    ) -> list[SelectableFile]:
        """Inspect target metadata and return selectable files without downloading."""
        name = options.filename or target.rstrip("/").split("/")[-1] or "download"
        return [SelectableFile(index=1, id="1", name=name, path=name, selected=True)]

    @abstractmethod
    async def download(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
        on_progress: ProgressCallback,
    ) -> Path:
        """Execute or resume the download task and return the output Path."""

    async def pause(self, task: DownloadTask) -> None:
        """Request cooperative pause of an active task."""

    async def resume(self, task: DownloadTask) -> None:
        """Clear pause flags before re-dispatching the task."""

    async def cancel(self, task: DownloadTask) -> None:
        """Request cooperative cancellation of an active task."""

    async def close(self) -> None:
        """Release any engine-level resources."""


class BaseResolverEngine(BaseEngine):
    """Base engine for file hosts/cloud folders that resolve URLs and delegate to HttpEngine."""

    def __init__(self, http_engine: HttpEngine) -> None:
        self.http_engine = http_engine
        self._paused_tasks: set[str] = set()
        self._cancelled_tasks: set[str] = set()

    @abstractmethod
    async def resolve(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
    ) -> list[ResolvedItem]:
        """Resolve the task target into one or more direct HTTP download items."""

    async def inspect(
        self,
        target: str,
        session: aiohttp.ClientSession,
        options: DownloadOptions,
    ) -> list[SelectableFile]:
        """Resolve container items and apply any pre-configured selection filters."""
        temp_task = DownloadTask(
            url=target,
            source_type=self.source_type,
            options=options,
        )
        items = await self.resolve(temp_task, session)
        files = self._items_to_selectable(items)
        return FileSelector.apply_selection(files, options)

    @staticmethod
    def _items_to_selectable(items: list[ResolvedItem]) -> list[SelectableFile]:
        result: list[SelectableFile] = []
        for idx, item in enumerate(items, start=1):
            item.index = idx
            name = item.filename or f"file_{idx}"
            rel_path = f"{item.subfolder.strip('/')}/{name}" if item.subfolder else name
            result.append(
                SelectableFile(
                    index=idx,
                    id=str(idx),
                    name=name,
                    path=rel_path,
                    size_bytes=item.total_bytes,
                    selected=True,
                )
            )
        return result

    async def download(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
        on_progress: ProgressCallback,
    ) -> Path:
        """Resolve files, apply selection, and transfer selected items via HttpEngine."""
        self._paused_tasks.discard(task.task_id)
        self._cancelled_tasks.discard(task.task_id)

        task.status = DownloadStatus.RESOLVING
        task.touch()
        await on_progress(task)

        items = await self.resolve(task, session)
        if not items:
            raise ValueError(f"No downloadable files found for {task.url}")

        if not task.files:
            task.files = self._items_to_selectable(items)
            FileSelector.apply_selection(task.files, task.options)
        else:
            # Ensure item indices match and re-apply if explicit options changed.
            for idx, item in enumerate(items, start=1):
                item.index = idx

        if task.options.pause_for_selection and not task.metadata.get("selection_confirmed"):
            task.status = DownloadStatus.WAITING_SELECTION
            task.touch()
            await on_progress(task)
            raise WaitingSelectionError("Waiting for file selection")

        selected_indices = {f.index for f in task.files if f.selected}
        selected_items = [item for item in items if item.index in selected_indices]
        if not selected_items:
            raise ValueError("No files selected for download.")

        if len(selected_items) == 1 and task.options.filename:
            selected_items[0].filename = task.options.filename

        known_sizes = [i.total_bytes for i in selected_items if i.total_bytes is not None]
        if len(known_sizes) == len(selected_items):
            task.total_bytes = sum(known_sizes)

        base_dir = Path(task.options.output_dir)
        base_dir.mkdir(parents=True, exist_ok=True)
        root_name = task.name or (
            selected_items[0].filename if len(selected_items) == 1 else f"{self.source_type.value}_{task.task_id}"
        )
        task.name = root_name or task.url
        task.status = DownloadStatus.DOWNLOADING
        task.touch()
        await on_progress(task)

        completed_bytes_offset = 0
        last_output_path = base_dir

        for item in selected_items:
            if task.task_id in self._cancelled_tasks:
                raise DownloadCancelledError("Download cancelled")
            if task.task_id in self._paused_tasks:
                raise DownloadPausedError("Download paused")

            item_dir = base_dir / item.subfolder if item.subfolder else base_dir
            item_dir.mkdir(parents=True, exist_ok=True)
            item_conns = (
                min(task.options.connections, item.max_connections)
                if item.max_connections
                else task.options.connections
            )

            merged_headers = {**task.options.headers, **item.headers}
            merged_cookies = {**task.options.cookies, **item.cookies}

            item_options = task.options.model_copy(
                update={
                    "output_dir": str(item_dir),
                    "filename": item.filename,
                    "connections": item_conns,
                    "headers": merged_headers,
                    "cookies": merged_cookies,
                }
            )
            sub_task = DownloadTask(
                task_id=f"{task.task_id}_item_{item.index}",
                url=item.url,
                name=item.filename or "",
                source_type=SourceType.HTTP,
                options=item_options,
            )

            async def _relay_progress(st: DownloadTask) -> None:
                if task.task_id in self._cancelled_tasks:
                    await self.http_engine.cancel(sub_task)
                    return
                if task.task_id in self._paused_tasks:
                    await self.http_engine.pause(sub_task)
                    return
                task.downloaded_bytes = completed_bytes_offset + st.downloaded_bytes
                task.speed_bps = st.speed_bps
                task.connections = st.connections
                if len(selected_items) == 1 and st.total_bytes:
                    task.total_bytes = st.total_bytes
                    if st.name:
                        task.name = st.name
                if task.total_bytes and task.speed_bps > 0:
                    remaining = max(0, task.total_bytes - task.downloaded_bytes)
                    task.eta_seconds = remaining / task.speed_bps
                task.touch()
                await on_progress(task)

            last_output_path = await self.http_engine.download(sub_task, session, _relay_progress)
            completed_bytes_offset += sub_task.total_bytes or sub_task.downloaded_bytes
            task.downloaded_bytes = completed_bytes_offset

        return last_output_path if len(selected_items) == 1 else base_dir

    async def pause(self, task: DownloadTask) -> None:
        self._paused_tasks.add(task.task_id)
        for idx in range(1, max(2, len(task.files) + 1)):
            await self.http_engine.pause(
                DownloadTask(task_id=f"{task.task_id}_item_{idx}", url=task.url)
            )

    async def resume(self, task: DownloadTask) -> None:
        self._paused_tasks.discard(task.task_id)

    async def cancel(self, task: DownloadTask) -> None:
        self._cancelled_tasks.add(task.task_id)
        for idx in range(1, max(2, len(task.files) + 1)):
            await self.http_engine.cancel(
                DownloadTask(task_id=f"{task.task_id}_item_{idx}", url=task.url)
            )
