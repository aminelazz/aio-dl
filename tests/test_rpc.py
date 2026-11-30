"""Tests for JSON-RPC 2.0 HTTP POST, batch calls, two-phase selection, and WebSocket events."""

import asyncio
from pathlib import Path

import pytest
from aiohttp import web

from aio_dl.engines.bencode import bencode
from aio_dl.manager import DownloadManager
from aio_dl.models import DownloadStatus
from aio_dl.rpc.client import JsonRpcClient, JsonRpcClientError
from aio_dl.rpc.protocol import METHOD_NOT_FOUND, TASK_NOT_FOUND
from aio_dl.rpc.server import JsonRpcServer


@pytest.mark.asyncio
async def test_jsonrpc_http_batch_and_ws_notifications(tmp_path: Path):
    file_data = b"RPC-TEST-PAYLOAD" * 100

    async def handle_file(request: web.Request) -> web.Response:
        if request.method == "HEAD":
            return web.Response(headers={"Content-Length": str(len(file_data))})
        return web.Response(body=file_data, headers={"Content-Length": str(len(file_data))})

    app = web.Application()
    app.router.add_route("*", "/asset.bin", handle_file)
    file_runner = web.AppRunner(app)
    await file_runner.setup()
    file_site = web.TCPSite(file_runner, "127.0.0.1", 0)
    await file_site.start()
    file_port = file_site._server.sockets[0].getsockname()[1]

    manager = DownloadManager()
    server = JsonRpcServer(manager, host="127.0.0.1", port=0, secret="mysecret")
    await server.start()
    rpc_url = f"http://127.0.0.1:{server.actual_port}"

    events_received: list[str] = []

    async def _listen_ws(client: JsonRpcClient) -> None:
        async for notif in client.subscribe_events():
            events_received.append(notif.get("method", ""))
            if notif.get("method") == "dl.on_complete":
                break

    try:
        async with JsonRpcClient(rpc_url, secret="mysecret") as client:
            ws_task = asyncio.create_task(_listen_ws(client))
            await asyncio.sleep(0.05)

            added = await client.add(
                f"http://127.0.0.1:{file_port}/asset.bin",
                output_dir=str(tmp_path),
            )
            tid = added["task_id"]

            await asyncio.wait_for(ws_task, timeout=5.0)
            assert "dl.on_complete" in events_received

            # Batch call: dl.status + dl.stats
            status_res, stats_res = await client.batch(
                [("dl.status", {"task_id": tid}), ("dl.stats", {})]
            )
            assert status_res["status"] == DownloadStatus.COMPLETED.value
            assert stats_res["completed_count"] == 1

            # Inspect a local multi-file .torrent via dl.inspect
            torrent_path = tmp_path / "test.torrent"
            torrent_path.write_bytes(
                bencode(
                    {
                        b"info": {
                            b"name": b"Bundle",
                            b"piece length": 16384,
                            b"pieces": b"\x00" * 20,
                            b"files": [
                                {b"length": 100, b"path": [b"a.txt"]},
                                {b"length": 200, b"path": [b"b.mkv"]},
                            ],
                        }
                    }
                )
            )
            inspected = await client.inspect(str(torrent_path), include_pattern="*.mkv")
            assert [f["selected"] for f in inspected] == [False, True]

            # Error codes verification
            with pytest.raises(JsonRpcClientError) as exc_info:
                await client.call("dl.nonexistent", {})
            assert exc_info.value.code == METHOD_NOT_FOUND

            with pytest.raises(JsonRpcClientError) as exc_info2:
                await client.status("missing_id")
            assert exc_info2.value.code == TASK_NOT_FOUND
    finally:
        await server.close()
        await file_runner.cleanup()
