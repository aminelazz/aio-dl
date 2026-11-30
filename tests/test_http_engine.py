"""Tests for HttpEngine multi-segment range downloads, pause/resume, and single-stream fallback."""

import hashlib
import os
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from aio_dl.engines.http import HttpEngine
from aio_dl.manager import DownloadManager
from aio_dl.models import DownloadOptions, DownloadStatus, DownloadTask


@pytest.mark.asyncio
async def test_http_multipart_and_resume(tmp_path: Path):
    payload = os.urandom(300 * 1024)  # 300 KiB
    expected_sha = hashlib.sha256(payload).hexdigest()
    range_requests = 0

    async def handle_file(request: web.Request) -> web.StreamResponse:
        nonlocal range_requests
        if request.method == "HEAD":
            return web.Response(
                headers={
                    "Content-Length": str(len(payload)),
                    "Accept-Ranges": "bytes",
                    "Content-Disposition": 'attachment; filename="payload.bin"',
                }
            )
        rng = request.headers.get("Range")
        if rng:
            range_requests += 1
            spec = rng.replace("bytes=", "")
            start_s, end_s = spec.split("-")
            start = int(start_s)
            end = int(end_s) if end_s else len(payload) - 1
            slice_bytes = payload[start : end + 1]
            return web.Response(
                status=206,
                body=slice_bytes,
                headers={
                    "Content-Length": str(len(slice_bytes)),
                    "Content-Range": f"bytes {start}-{end}/{len(payload)}",
                    "Accept-Ranges": "bytes",
                },
            )
        return web.Response(body=payload, headers={"Content-Length": str(len(payload))})

    app = web.Application()
    app.router.add_route("*", "/payload", handle_file)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        async with DownloadManager() as manager:
            opts = DownloadOptions(output_dir=str(tmp_path), connections=4)
            task = await manager.add(f"http://127.0.0.1:{port}/payload", opts)
            done = await manager.wait(task.task_id)
            assert done.status == DownloadStatus.COMPLETED
            assert done.name == "payload.bin"
            assert done.total_bytes == len(payload)
            assert done.downloaded_bytes == len(payload)
            assert range_requests >= 4
            out_file = tmp_path / "payload.bin"
            assert hashlib.sha256(out_file.read_bytes()).hexdigest() == expected_sha
            assert not (tmp_path / "payload.bin.part").exists()
            assert not (tmp_path / "payload.bin.part.aio.json").exists()
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_http_single_stream_fallback(tmp_path: Path):
    payload = b"hello-single-stream-world" * 100

    async def handle_no_range(request: web.Request) -> web.Response:
        if request.method == "HEAD":
            return web.Response(headers={"Content-Length": str(len(payload))})
        return web.Response(body=payload, headers={"Content-Length": str(len(payload))})

    app = web.Application()
    app.router.add_route("*", "/noranges.txt", handle_no_range)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        engine = HttpEngine(min_segment_size=1024)
        task = DownloadTask(
            url=f"http://127.0.0.1:{port}/noranges.txt",
            options=DownloadOptions(output_dir=str(tmp_path), connections=4),
        )

        async def _noop(t: DownloadTask) -> None:
            return None

        async with aiohttp.ClientSession() as session:
            out = await engine.download(task, session, _noop)
        assert out.read_bytes() == payload
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_http_pause_and_resume(tmp_path: Path):
    payload = os.urandom(256 * 1024)

    async def handle_slow(request: web.Request) -> web.StreamResponse:
        if request.method == "HEAD":
            return web.Response(
                headers={"Content-Length": str(len(payload)), "Accept-Ranges": "bytes"}
            )
        rng = request.headers.get("Range", "bytes=0-")
        start_s, end_s = rng.replace("bytes=", "").split("-")
        start = int(start_s)
        end = int(end_s) if end_s else len(payload) - 1
        chunk = payload[start : end + 1]
        resp = web.StreamResponse(
            status=206,
            headers={
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {start}-{end}/{len(payload)}",
                "Accept-Ranges": "bytes",
            },
        )
        await resp.prepare(request)
        step = 16384
        for idx in range(0, len(chunk), step):
            await resp.write(chunk[idx : idx + step])
            await asyncio.sleep(0.02)
        await resp.write_eof()
        return resp

    import asyncio

    app = web.Application()
    app.router.add_route("*", "/slow.bin", handle_slow)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        async with DownloadManager() as manager:
            task = await manager.add(
                f"http://127.0.0.1:{port}/slow.bin",
                DownloadOptions(output_dir=str(tmp_path), connections=2),
            )
            await asyncio.sleep(0.06)
            paused = await manager.pause(task.task_id)
            assert paused.status == DownloadStatus.PAUSED
            assert (tmp_path / "slow.bin.part.aio.json").exists()

            await manager.resume(task.task_id)
            finished = await manager.wait(task.task_id)
            assert finished.status == DownloadStatus.COMPLETED
            assert (tmp_path / "slow.bin").read_bytes() == payload
    finally:
        await runner.cleanup()
