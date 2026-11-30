"""Async yt-dlp engine for YouTube and 1000+ media sites with playlist selection."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
import yt_dlp

from aio_dl.engines.base import (
    BaseEngine,
    DownloadCancelledError,
    DownloadPausedError,
    ProgressCallback,
    WaitingSelectionError,
)
from aio_dl.models import (
    DownloadOptions,
    DownloadStatus,
    DownloadTask,
    SelectableFile,
    SourceType,
)
from aio_dl.selector import FileSelector

MEDIA_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "music.youtube.com",
    "twitch.tv",
    "vimeo.com",
    "soundcloud.com",
    "tiktok.com",
    "twitter.com",
    "x.com",
    "dailymotion.com",
    "bilibili.com",
    "reddit.com",
    "v.redd.it",
    "instagram.com",
    "facebook.com",
    "fb.watch",
    "rumble.com",
)


class YtDlpEngine(BaseEngine):
    """Async wrapper around yt-dlp with event-loop progress bridging & playlist selection."""

    source_type = SourceType.YOUTUBE

    def __init__(self) -> None:
        self._paused_tasks: set[str] = set()
        self._cancelled_tasks: set[str] = set()

    @classmethod
    def can_handle(cls, target: str) -> bool:
        if not target.lower().startswith(("http://", "https://")):
            return False
        host = urlparse(target).netloc.lower()
        return any(host == dom or host.endswith(f".{dom}") for dom in MEDIA_DOMAINS)

    @staticmethod
    def _extract_info_sync(target: str, opts: dict[str, Any]) -> dict[str, Any]:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(target, download=False)
            return info or {}

    @staticmethod
    def _info_to_selectable(info: dict[str, Any]) -> list[SelectableFile]:
        entries = info.get("entries")
        if entries is not None:
            result: list[SelectableFile] = []
            for idx, entry in enumerate(list(entries), start=1):
                if not entry:
                    continue
                title = entry.get("title") or entry.get("id") or f"item_{idx}"
                ext = entry.get("ext") or "mp4"
                size = entry.get("filesize") or entry.get("filesize_approx")
                result.append(
                    SelectableFile(
                        index=idx,
                        id=str(entry.get("id") or idx),
                        name=f"{title}.{ext}",
                        path=f"{title}.{ext}",
                        size_bytes=int(size) if size else None,
                        selected=True,
                    )
                )
            if result:
                return result

        title = info.get("title") or info.get("id") or "video"
        ext = info.get("ext") or "mp4"
        size = info.get("filesize") or info.get("filesize_approx")
        return [
            SelectableFile(
                index=1,
                id=str(info.get("id") or "1"),
                name=f"{title}.{ext}",
                path=f"{title}.{ext}",
                size_bytes=int(size) if size else None,
                selected=True,
            )
        ]

    async def inspect(
        self,
        target: str,
        session: aiohttp.ClientSession,
        options: DownloadOptions,
    ) -> list[SelectableFile]:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": "in_playlist",
            "skip_download": True,
        }
        info = await asyncio.to_thread(self._extract_info_sync, target, ydl_opts)
        files = self._info_to_selectable(info)
        return FileSelector.apply_selection(files, options)

    async def download(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
        on_progress: ProgressCallback,
    ) -> Path:
        self._paused_tasks.discard(task.task_id)
        self._cancelled_tasks.discard(task.task_id)

        out_dir = Path(task.options.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        task.status = DownloadStatus.RESOLVING
        task.output_path = str(out_dir)
        task.touch()
        await on_progress(task)

        needs_inspect = bool(
            task.options.pause_for_selection
            or task.options.include_pattern
            or task.options.exclude_pattern
        )
        if needs_inspect and not task.files:
            inspect_opts = {
                "quiet": True,
                "no_warnings": True,
                "extract_flat": "in_playlist",
                "skip_download": True,
            }
            info = await asyncio.to_thread(self._extract_info_sync, task.url, inspect_opts)
            task.name = info.get("title") or task.name or task.url
            task.files = self._info_to_selectable(info)
            FileSelector.apply_selection(task.files, task.options)

        if task.options.pause_for_selection and not task.metadata.get("selection_confirmed"):
            task.status = DownloadStatus.WAITING_SELECTION
            task.touch()
            await on_progress(task)
            raise WaitingSelectionError("Waiting for playlist/video selection")

        loop = asyncio.get_running_loop()
        last_emit = 0.0
        captured_path: list[Path] = []

        def _hook(d: dict[str, Any]) -> None:
            nonlocal last_emit
            if task.task_id in self._cancelled_tasks:
                raise DownloadCancelledError("yt-dlp download cancelled")
            if task.task_id in self._paused_tasks:
                raise DownloadPausedError("yt-dlp download paused")

            status = d.get("status")
            fname = d.get("filename")
            if fname:
                p = Path(fname)
                if not captured_path:
                    captured_path.append(p)
                else:
                    captured_path[0] = p
                if not task.name:
                    task.name = p.name

            if status == "downloading":
                now = time.monotonic()
                if now - last_emit < 0.2:
                    return
                last_emit = now
                downloaded = int(d.get("downloaded_bytes") or 0)
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                speed = float(d.get("speed") or 0.0)
                eta = d.get("eta")

                def _update() -> None:
                    task.status = DownloadStatus.DOWNLOADING
                    task.downloaded_bytes = downloaded
                    if total:
                        task.total_bytes = int(total)
                    task.speed_bps = speed
                    task.eta_seconds = float(eta) if eta is not None else None
                    task.connections = 1
                    task.touch()
                    asyncio.create_task(on_progress(task))

                loop.call_soon_threadsafe(_update)
            elif status == "finished":
                total = d.get("total_bytes") or d.get("downloaded_bytes")

                def _finish_item() -> None:
                    if total:
                        task.total_bytes = int(total)
                        task.downloaded_bytes = int(total)
                    task.speed_bps = 0.0
                    task.eta_seconds = 0.0
                    task.touch()
                    asyncio.create_task(on_progress(task))

                loop.call_soon_threadsafe(_finish_item)

        outtmpl = (
            str(out_dir / task.options.filename)
            if task.options.filename
            else str(out_dir / "%(title)s.%(ext)s")
        )
        ydl_opts: dict[str, Any] = {
            "format": task.options.format_selector,
            "outtmpl": outtmpl,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "progress_hooks": [_hook],
        }
        if task.files:
            sel = FileSelector.selected_indices_string(task.files)
            if sel:
                ydl_opts["playlist_items"] = sel
        elif task.options.select_files:
            ydl_opts["playlist_items"] = task.options.select_files

        if task.options.speed_limit_bps:
            ydl_opts["ratelimit"] = task.options.speed_limit_bps

        def _run_sync() -> Path:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(task.url, download=True)
                if info:
                    if not task.name:
                        task.name = info.get("title") or task.name
                    prepared = ydl.prepare_filename(info)
                    if prepared:
                        return Path(prepared)
            return captured_path[0] if captured_path else out_dir

        task.status = DownloadStatus.DOWNLOADING
        task.touch()
        await on_progress(task)

        result_path = await asyncio.to_thread(_run_sync)
        task.output_path = str(result_path)
        task.touch()
        await on_progress(task)
        return result_path

    async def pause(self, task: DownloadTask) -> None:
        self._paused_tasks.add(task.task_id)

    async def resume(self, task: DownloadTask) -> None:
        self._paused_tasks.discard(task.task_id)

    async def cancel(self, task: DownloadTask) -> None:
        self._cancelled_tasks.add(task.task_id)
