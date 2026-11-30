"""Native pure-Python async multi-segment HTTP/HTTPS download engine."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse

import aiofiles
import aiohttp

from aio_dl.engines.base import (
    BaseEngine,
    DownloadCancelledError,
    DownloadPausedError,
    ProgressCallback,
)
from aio_dl.models import (
    DownloadOptions,
    DownloadStatus,
    DownloadTask,
    SegmentInfo,
    SelectableFile,
    SourceType,
)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


class HttpEngine(BaseEngine):
    """Multi-connection segmented async HTTP/HTTPS downloader with .part + .aio.json resume."""

    source_type = SourceType.HTTP

    def __init__(self, min_segment_size: int = 64 * 1024, chunk_size: int = 64 * 1024) -> None:
        self.min_segment_size = min_segment_size
        self.chunk_size = chunk_size
        self._paused_tasks: set[str] = set()
        self._cancelled_tasks: set[str] = set()

    @classmethod
    def can_handle(cls, target: str) -> bool:
        return target.lower().startswith(("http://", "https://"))

    async def inspect(
        self,
        target: str,
        session: aiohttp.ClientSession,
        options: DownloadOptions,
    ) -> list[SelectableFile]:
        filename, total_bytes, _ = await self._probe_url(target, session, options)
        final_name = options.filename or filename
        return [
            SelectableFile(
                index=1,
                id="1",
                name=final_name,
                path=final_name,
                size_bytes=total_bytes,
                selected=True,
            )
        ]

    @staticmethod
    def _extract_filename(url: str, headers: aiohttp.typedefs.CIMultiDictProxy | dict[str, str]) -> str:
        cd = headers.get("Content-Disposition", "") or headers.get("content-disposition", "")
        if cd:
            utf8_match = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;\r\n]+)", cd)
            if utf8_match:
                return unquote(utf8_match.group(1).strip().strip('"'))
            plain_match = re.search(r'filename\s*=\s*"?([^";\r\n]+)"?', cd)
            if plain_match:
                return unquote(plain_match.group(1).strip())

        parsed = urlparse(url)
        candidate = unquote(Path(parsed.path).name)
        if candidate and candidate != "/":
            return candidate
        return "download.bin"

    def _build_headers(self, options: DownloadOptions) -> dict[str, str]:
        headers = {"User-Agent": DEFAULT_USER_AGENT}
        headers.update(options.headers)
        if options.cookies and "Cookie" not in headers:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in options.cookies.items())
        return headers

    async def _probe_url(
        self,
        url: str,
        session: aiohttp.ClientSession,
        options: DownloadOptions,
    ) -> tuple[str, Optional[int], bool]:
        headers = self._build_headers(options)
        filename = options.filename or ""
        total_bytes: Optional[int] = None
        supports_ranges = False

        try:
            async with session.head(url, headers=headers, allow_redirects=True) as resp:
                if resp.status < 400:
                    if not filename:
                        filename = self._extract_filename(str(resp.url), resp.headers)
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit():
                        total_bytes = int(cl)
                    ar = resp.headers.get("Accept-Ranges", "").lower()
                    supports_ranges = "bytes" in ar
        except aiohttp.ClientError:
            pass

        if total_bytes is None or not supports_ranges:
            probe_headers = {**headers, "Range": "bytes=0-0"}
            try:
                async with session.get(url, headers=probe_headers, allow_redirects=True) as resp:
                    if not filename:
                        filename = self._extract_filename(str(resp.url), resp.headers)
                    if resp.status == 206:
                        supports_ranges = True
                        cr = resp.headers.get("Content-Range", "")
                        match = re.search(r"bytes\s+\d+-\d+/(\d+|\*)", cr)
                        if match and match.group(1).isdigit():
                            total_bytes = int(match.group(1))
                    elif resp.status == 200 and total_bytes is None:
                        cl = resp.headers.get("Content-Length")
                        if cl and cl.isdigit():
                            total_bytes = int(cl)
            except aiohttp.ClientError:
                pass

        if not filename:
            filename = self._extract_filename(url, {})
        return filename, total_bytes, supports_ranges

    @staticmethod
    def _build_segments(total_bytes: int, connections: int) -> list[SegmentInfo]:
        conns = max(1, min(connections, total_bytes))
        part_size = total_bytes // conns
        segments: list[SegmentInfo] = []
        offset = 0
        for i in range(conns):
            end = total_bytes - 1 if i == conns - 1 else offset + part_size - 1
            segments.append(SegmentInfo(index=i, start_byte=offset, end_byte=end))
            offset = end + 1
        return segments

    @staticmethod
    def _save_meta(meta_path: Path, segments: list[SegmentInfo], total_bytes: int) -> None:
        payload = {
            "total_bytes": total_bytes,
            "segments": [s.model_dump() for s in segments],
        }
        meta_path.write_text(json.dumps(payload), encoding="utf-8")

    @staticmethod
    def _load_meta(meta_path: Path, total_bytes: int) -> Optional[list[SegmentInfo]]:
        if not meta_path.exists():
            return None
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            if data.get("total_bytes") != total_bytes:
                return None
            return [SegmentInfo.model_validate(item) for item in data["segments"]]
        except Exception:
            return None

    async def download(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
        on_progress: ProgressCallback,
    ) -> Path:
        self._paused_tasks.discard(task.task_id)
        self._cancelled_tasks.discard(task.task_id)

        task.status = DownloadStatus.RESOLVING
        task.touch()
        await on_progress(task)

        filename, total_bytes, supports_ranges = await self._probe_url(
            task.url, session, task.options
        )
        if task.options.filename:
            filename = task.options.filename

        out_dir = Path(task.options.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        final_path = out_dir / filename
        part_path = out_dir / f"{filename}.part"
        meta_path = out_dir / f"{filename}.part.aio.json"

        task.name = filename
        task.total_bytes = total_bytes
        task.output_path = str(final_path)
        if not task.files:
            task.files = [
                SelectableFile(
                    index=1,
                    id="1",
                    name=filename,
                    path=filename,
                    size_bytes=total_bytes,
                    selected=True,
                )
            ]

        task.status = DownloadStatus.DOWNLOADING
        task.touch()
        await on_progress(task)

        use_multipart = (
            supports_ranges
            and total_bytes is not None
            and total_bytes >= self.min_segment_size
            and task.options.connections > 1
        )

        if use_multipart and total_bytes is not None:
            await self._download_multipart(
                task, session, part_path, meta_path, total_bytes, on_progress
            )
        else:
            await self._download_single(task, session, part_path, supports_ranges, on_progress)

        if meta_path.exists():
            meta_path.unlink(missing_ok=True)
        if part_path.exists():
            part_path.replace(final_path)

        task.speed_bps = 0.0
        task.eta_seconds = 0.0
        task.connections = 0
        task.touch()
        await on_progress(task)
        return final_path

    async def _download_multipart(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
        part_path: Path,
        meta_path: Path,
        total_bytes: int,
        on_progress: ProgressCallback,
    ) -> None:
        loaded_segments = self._load_meta(meta_path, total_bytes) if part_path.exists() else None
        if loaded_segments:
            segments = loaded_segments
        else:
            segments = self._build_segments(total_bytes, task.options.connections)
            # Pre-allocate sparse/zero file for safe concurrent offset writes
            with open(part_path, "wb") as fp:
                fp.truncate(total_bytes)
            await asyncio.to_thread(self._save_meta, meta_path, segments, total_bytes)

        task.segments = segments
        task.connections = sum(1 for s in segments if not s.completed)
        task.downloaded_bytes = sum(s.downloaded_bytes for s in segments)

        write_lock = asyncio.Lock()
        headers = self._build_headers(task.options)
        last_emit = time.monotonic()
        last_bytes = task.downloaded_bytes
        ema_speed = 0.0

        async def _emit_progress(force: bool = False) -> None:
            nonlocal last_emit, last_bytes, ema_speed
            now = time.monotonic()
            dt = now - last_emit
            if not force and dt < 0.25:
                return
            current_bytes = sum(s.downloaded_bytes for s in segments)
            if dt > 0:
                inst_speed = max(0.0, (current_bytes - last_bytes) / dt)
                ema_speed = inst_speed if ema_speed == 0.0 else (0.35 * inst_speed + 0.65 * ema_speed)
            last_emit = now
            last_bytes = current_bytes
            task.downloaded_bytes = current_bytes
            task.speed_bps = ema_speed
            task.connections = sum(1 for s in segments if not s.completed)
            if ema_speed > 0:
                task.eta_seconds = max(0, total_bytes - current_bytes) / ema_speed
            task.touch()
            await asyncio.to_thread(self._save_meta, meta_path, segments, total_bytes)
            await on_progress(task)

        async def _worker(seg: SegmentInfo) -> None:
            if seg.completed:
                return

            attempt = 0
            while True:
                if task.task_id in self._cancelled_tasks:
                    raise DownloadCancelledError("Download cancelled")
                if task.task_id in self._paused_tasks:
                    raise DownloadPausedError("Download paused")

                current_pos = seg.start_byte + seg.downloaded_bytes
                if current_pos > seg.end_byte:
                    seg.completed = True
                    return

                range_headers = {**headers, "Range": f"bytes={current_pos}-{seg.end_byte}"}
                try:
                    async with session.get(
                        task.url, headers=range_headers, allow_redirects=True
                    ) as resp:
                        if resp.status not in (200, 206):
                            raise aiohttp.ClientResponseError(
                                resp.request_info,
                                resp.history,
                                status=resp.status,
                                message=f"Unexpected HTTP {resp.status}",
                            )
                        async with aiofiles.open(part_path, "r+b") as fp:
                            write_offset = current_pos
                            async for chunk in resp.content.iter_chunked(self.chunk_size):
                                if task.task_id in self._cancelled_tasks:
                                    raise DownloadCancelledError("Download cancelled")
                                if task.task_id in self._paused_tasks:
                                    raise DownloadPausedError("Download paused")

                                max_allowed = (seg.end_byte - write_offset) + 1
                                if max_allowed <= 0:
                                    break
                                if len(chunk) > max_allowed:
                                    chunk = chunk[:max_allowed]

                                async with write_lock:
                                    await fp.seek(write_offset)
                                    await fp.write(chunk)
                                write_offset += len(chunk)
                                seg.downloaded_bytes += len(chunk)

                                if task.options.speed_limit_bps:
                                    per_conn = max(1024, task.options.speed_limit_bps // len(segments))
                                    await asyncio.sleep(len(chunk) / per_conn)

                                await _emit_progress(force=False)

                    if seg.start_byte + seg.downloaded_bytes > seg.end_byte:
                        seg.completed = True
                        return
                    # Incomplete stream without exception -> retry remainder
                    raise aiohttp.ClientPayloadError("Truncated segment stream")

                except (DownloadPausedError, DownloadCancelledError):
                    raise
                except Exception:
                    attempt += 1
                    if attempt > task.options.max_retries:
                        raise
                    await asyncio.sleep(min(10.0, 0.4 * (2 ** (attempt - 1))))

        try:
            await asyncio.gather(*(_worker(seg) for seg in segments))
        finally:
            await asyncio.to_thread(self._save_meta, meta_path, segments, total_bytes)
        await _emit_progress(force=True)

    async def _download_single(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
        part_path: Path,
        supports_ranges: bool,
        on_progress: ProgressCallback,
    ) -> None:
        headers = self._build_headers(task.options)
        existing_size = part_path.stat().st_size if (supports_ranges and part_path.exists()) else 0

        attempt = 0
        while True:
            if task.task_id in self._cancelled_tasks:
                raise DownloadCancelledError("Download cancelled")
            if task.task_id in self._paused_tasks:
                raise DownloadPausedError("Download paused")

            req_headers = dict(headers)
            mode = "wb"
            if supports_ranges and existing_size > 0:
                req_headers["Range"] = f"bytes={existing_size}-"
                mode = "ab"
            else:
                existing_size = 0

            task.connections = 1
            last_emit = time.monotonic()
            last_bytes = existing_size
            ema_speed = 0.0

            try:
                async with session.get(task.url, headers=req_headers, allow_redirects=True) as resp:
                    if resp.status == 416 and task.total_bytes and existing_size >= task.total_bytes:
                        task.downloaded_bytes = task.total_bytes
                        return
                    if resp.status >= 400:
                        raise aiohttp.ClientResponseError(
                            resp.request_info,
                            resp.history,
                            status=resp.status,
                            message=f"HTTP {resp.status}",
                        )
                    if resp.status == 200 and mode == "ab":
                        # Server ignored Range header; restart from 0
                        existing_size = 0
                        mode = "wb"

                    if task.total_bytes is None:
                        cl = resp.headers.get("Content-Length")
                        if cl and cl.isdigit():
                            task.total_bytes = existing_size + int(cl)

                    task.downloaded_bytes = existing_size
                    async with aiofiles.open(part_path, mode) as fp:
                        async for chunk in resp.content.iter_chunked(self.chunk_size):
                            if task.task_id in self._cancelled_tasks:
                                raise DownloadCancelledError("Download cancelled")
                            if task.task_id in self._paused_tasks:
                                raise DownloadPausedError("Download paused")

                            await fp.write(chunk)
                            existing_size += len(chunk)
                            task.downloaded_bytes = existing_size

                            if task.options.speed_limit_bps:
                                await asyncio.sleep(len(chunk) / task.options.speed_limit_bps)

                            now = time.monotonic()
                            dt = now - last_emit
                            if dt >= 0.25:
                                inst = max(0.0, (existing_size - last_bytes) / dt)
                                ema_speed = inst if ema_speed == 0.0 else (0.35 * inst + 0.65 * ema_speed)
                                task.speed_bps = ema_speed
                                if task.total_bytes and ema_speed > 0:
                                    task.eta_seconds = max(0, task.total_bytes - existing_size) / ema_speed
                                last_emit = now
                                last_bytes = existing_size
                                task.touch()
                                await on_progress(task)
                task.downloaded_bytes = existing_size
                task.touch()
                await on_progress(task)
                return
            except (DownloadPausedError, DownloadCancelledError):
                raise
            except Exception:
                attempt += 1
                if attempt > task.options.max_retries:
                    raise
                await asyncio.sleep(min(10.0, 0.4 * (2 ** (attempt - 1))))

    async def pause(self, task: DownloadTask) -> None:
        self._paused_tasks.add(task.task_id)

    async def resume(self, task: DownloadTask) -> None:
        self._paused_tasks.discard(task.task_id)

    async def cancel(self, task: DownloadTask) -> None:
        self._cancelled_tasks.add(task.task_id)
