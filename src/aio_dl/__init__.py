"""aio-dl: Universal asynchronous Python download manager."""

from __future__ import annotations

from typing import Optional

from aio_dl.events import EventBus
from aio_dl.manager import DownloadManager, TaskNotFoundError
from aio_dl.models import (
    DownloadOptions,
    DownloadStatus,
    DownloadTask,
    GlobalStats,
    ResolvedItem,
    SegmentInfo,
    SelectableFile,
    SourceType,
)
from aio_dl.rpc import JsonRpcClient, JsonRpcServer
from aio_dl.selector import FileSelector

__version__ = "0.1.0"


async def inspect(
    target: str,
    options: Optional[DownloadOptions] = None,
) -> list[SelectableFile]:
    """Inspect a URL, magnet, or .torrent and return selectable files without downloading."""
    async with DownloadManager() as manager:
        return await manager.inspect(target, options=options)


async def download(
    target: str,
    options: Optional[DownloadOptions] = None,
) -> DownloadTask:
    """One-shot async helper to download a single target and return its final DownloadTask."""
    async with DownloadManager() as manager:
        task = await manager.add(target, options=options)
        return await manager.wait(task.task_id)


__all__ = [
    "__version__",
    "DownloadManager",
    "DownloadOptions",
    "DownloadStatus",
    "DownloadTask",
    "EventBus",
    "FileSelector",
    "GlobalStats",
    "JsonRpcClient",
    "JsonRpcServer",
    "ResolvedItem",
    "SegmentInfo",
    "SelectableFile",
    "SourceType",
    "TaskNotFoundError",
    "download",
    "inspect",
]
