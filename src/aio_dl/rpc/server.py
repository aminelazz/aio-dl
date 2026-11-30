"""JSON-RPC 2.0 HTTP POST (/jsonrpc) and WebSocket (/ws) server."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Optional

from aiohttp import WSMsgType, web

from aio_dl.manager import DownloadManager, TaskNotFoundError
from aio_dl.models import DownloadOptions, DownloadStatus, DownloadTask
from aio_dl.rpc.protocol import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    TASK_NOT_FOUND,
    JsonRpcErrorObject,
    JsonRpcNotification,
    JsonRpcRequest,
    JsonRpcResponse,
)


class JsonRpcServer:
    """Async JSON-RPC 2.0 server over HTTP POST and WebSocket with real-time notifications."""

    def __init__(
        self,
        manager: DownloadManager,
        host: str = "127.0.0.1",
        port: int = 6801,
        secret: Optional[str] = None,
    ) -> None:
        self.manager = manager
        self.host = host
        self.port = port
        self.secret = secret
        self._ws_clients: set[web.WebSocketResponse] = set()
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._shutdown_event = asyncio.Event()
        self._last_ws_progress: dict[str, float] = {}

        self._methods: dict[str, Any] = {
            "dl.add": self._m_add,
            "aria2.addUri": self._m_aria2_add_uri,
            "dl.add_torrent": self._m_add_torrent,
            "aria2.addTorrent": self._m_aria2_add_torrent,
            "dl.inspect": self._m_inspect,
            "dl.get_files": self._m_get_files,
            "aria2.getFiles": self._m_get_files,
            "dl.select_files": self._m_select_files,
            "aria2.changeOption": self._m_aria2_change_option,
            "dl.status": self._m_status,
            "aria2.tellStatus": self._m_status,
            "dl.list": self._m_list,
            "aria2.tellActive": self._m_aria2_tell_active,
            "dl.pause": self._m_pause,
            "aria2.pause": self._m_pause,
            "dl.resume": self._m_resume,
            "aria2.unpause": self._m_resume,
            "dl.cancel": self._m_cancel,
            "aria2.remove": self._m_cancel,
            "dl.remove": self._m_remove,
            "dl.stats": self._m_stats,
            "aria2.getGlobalStat": self._m_stats,
            "dl.shutdown": self._m_shutdown,
            "aria2.shutdown": self._m_shutdown,
        }

        self.manager.events.subscribe_all(self._broadcast_event)

    @property
    def actual_port(self) -> int:
        """Return the bound TCP port (useful when started with port=0)."""
        if self._site and self._site._server and self._site._server.sockets:
            return int(self._site._server.sockets[0].getsockname()[1])
        return self.port

    def _build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/jsonrpc", self._handle_http_rpc)
        app.router.add_get("/ws", self._handle_ws)
        app.router.add_get("/health", self._handle_health)
        return app

    async def start(self) -> None:
        """Start the DownloadManager and bind the aiohttp HTTP/WebSocket server."""
        await self.manager.start()
        app = self._build_app()
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()

    async def serve_forever(self) -> None:
        """Run the server until `dl.shutdown` or close() is called."""
        await self.start()
        try:
            await self._shutdown_event.wait()
        finally:
            await self.close()

    async def close(self) -> None:
        """Close WebSocket clients, HTTP server, and DownloadManager."""
        self.manager.events.unsubscribe(self._broadcast_event)
        for ws in list(self._ws_clients):
            await ws.close()
        self._ws_clients.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
        await self.manager.close()

    def _is_authorized(self, request: web.Request) -> bool:
        if not self.secret:
            return True
        auth = request.headers.get("Authorization", "")
        if auth == f"Bearer {self.secret}":
            return True
        if request.query.get("secret") == self.secret:
            return True
        return False

    async def _handle_health(self, request: web.Request) -> web.Response:
        stats = self.manager.stats()
        return web.json_response({"status": "ok", "stats": stats.model_dump(mode="json")})

    async def _handle_http_rpc(self, request: web.Request) -> web.Response:
        if not self._is_authorized(request):
            return web.json_response({"error": "Unauthorized"}, status=401)

        try:
            raw_text = await request.text()
            payload = json.loads(raw_text)
        except Exception:
            err = JsonRpcResponse(
                id=None,
                error=JsonRpcErrorObject(code=PARSE_ERROR, message="Parse error"),
            )
            return web.json_response(err.to_payload(), status=400)

        if isinstance(payload, list):
            if not payload:
                err = JsonRpcResponse(
                    id=None,
                    error=JsonRpcErrorObject(code=INVALID_REQUEST, message="Invalid Request"),
                )
                return web.json_response(err.to_payload(), status=400)
            responses: list[dict[str, Any]] = []
            for item in payload:
                resp = await self._dispatch_single(item)
                if resp is not None:
                    responses.append(resp.to_payload())
            if not responses:
                return web.Response(status=204)
            return web.json_response(responses)

        resp = await self._dispatch_single(payload)
        if resp is None:
            return web.Response(status=204)
        return web.json_response(resp.to_payload())

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        if not self._is_authorized(request):
            raise web.HTTPUnauthorized(text="Unauthorized")

        ws = web.WebSocketResponse(heartbeat=30.0)
        await ws.prepare(request)
        self._ws_clients.add(ws)
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        payload = json.loads(msg.data)
                    except Exception:
                        err = JsonRpcResponse(
                            id=None,
                            error=JsonRpcErrorObject(code=PARSE_ERROR, message="Parse error"),
                        )
                        await ws.send_json(err.to_payload())
                        continue

                    if isinstance(payload, list):
                        resps = []
                        for item in payload:
                            r = await self._dispatch_single(item)
                            if r is not None:
                                resps.append(r.to_payload())
                        if resps:
                            await ws.send_json(resps)
                    else:
                        r = await self._dispatch_single(payload)
                        if r is not None:
                            await ws.send_json(r.to_payload())
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            self._ws_clients.discard(ws)
        return ws

    async def _broadcast_event(self, event_type: str, payload: Any) -> None:
        if not self._ws_clients:
            return
        if isinstance(payload, DownloadTask):
            if event_type == "dl.on_progress":
                now = time.monotonic()
                last = self._last_ws_progress.get(payload.task_id, 0.0)
                if now - last < 0.15:
                    return
                self._last_ws_progress[payload.task_id] = now
            data = self._serialize_task(payload)
        else:
            data = payload

        notif = JsonRpcNotification(method=event_type, params={"task": data}).model_dump()
        dead: list[web.WebSocketResponse] = []
        for ws in list(self._ws_clients):
            if ws.closed:
                dead.append(ws)
                continue
            try:
                await ws.send_json(notif)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._ws_clients.discard(ws)

    async def _dispatch_single(self, raw: Any) -> Optional[JsonRpcResponse]:
        if not isinstance(raw, dict):
            return JsonRpcResponse(
                id=None,
                error=JsonRpcErrorObject(code=INVALID_REQUEST, message="Invalid Request"),
            )
        req_id = raw.get("id")
        if raw.get("jsonrpc") != "2.0" or not isinstance(raw.get("method"), str):
            return JsonRpcResponse(
                id=req_id,
                error=JsonRpcErrorObject(code=INVALID_REQUEST, message="Invalid Request"),
            )

        try:
            req = JsonRpcRequest.model_validate(raw)
        except Exception as exc:
            return JsonRpcResponse(
                id=req_id,
                error=JsonRpcErrorObject(code=INVALID_REQUEST, message=str(exc)),
            )

        handler = self._methods.get(req.method)
        if handler is None:
            if req.id is None:
                return None
            return JsonRpcResponse(
                id=req.id,
                error=JsonRpcErrorObject(
                    code=METHOD_NOT_FOUND,
                    message=f"Method not found: {req.method}",
                ),
            )

        try:
            result = await handler(req.params)
            if req.id is None:
                return None
            return JsonRpcResponse(id=req.id, result=result)
        except TaskNotFoundError as exc:
            if req.id is None:
                return None
            return JsonRpcResponse(
                id=req.id,
                error=JsonRpcErrorObject(code=TASK_NOT_FOUND, message=str(exc)),
            )
        except (ValueError, TypeError) as exc:
            if req.id is None:
                return None
            return JsonRpcResponse(
                id=req.id,
                error=JsonRpcErrorObject(code=INVALID_PARAMS, message=str(exc)),
            )
        except Exception as exc:
            if req.id is None:
                return None
            return JsonRpcResponse(
                id=req.id,
                error=JsonRpcErrorObject(code=INTERNAL_ERROR, message=str(exc)),
            )

    @staticmethod
    def _serialize_task(task: DownloadTask) -> dict[str, Any]:
        data = task.model_dump(mode="json")
        data["progress_pct"] = round(task.progress_pct, 2)
        return data

    def _strip_secret(self, params: Any) -> Any:
        if isinstance(params, list) and params and isinstance(params[0], str) and params[0].startswith("token:"):
            return params[1:]
        return params

    @staticmethod
    def _parse_options(opt_dict: dict[str, Any]) -> DownloadOptions:
        mapped = dict(opt_dict)
        if "dir" in mapped and "output_dir" not in mapped:
            mapped["output_dir"] = mapped.pop("dir")
        if "out" in mapped and "filename" not in mapped:
            mapped["filename"] = mapped.pop("out")
        if "select-file" in mapped and "select_files" not in mapped:
            mapped["select_files"] = mapped.pop("select-file")
        return DownloadOptions.model_validate(mapped)

    async def _m_add(self, params: Any) -> dict[str, Any]:
        if isinstance(params, list):
            if not params:
                raise ValueError("Missing url parameter")
            url = str(params[0])
            opts = self._parse_options(params[1] if len(params) > 1 and isinstance(params[1], dict) else {})
        elif isinstance(params, dict):
            url = params.get("url")
            if not url:
                raise ValueError("Missing 'url' parameter")
            opt_data = params.get("options") if isinstance(params.get("options"), dict) else {
                k: v for k, v in params.items() if k != "url"
            }
            opts = self._parse_options(opt_data)
        else:
            raise ValueError("params must be object or array")

        task = await self.manager.add(url, opts)
        return self._serialize_task(task)

    async def _m_aria2_add_uri(self, params: Any) -> str:
        cleaned = self._strip_secret(params)
        if not isinstance(cleaned, list) or not cleaned or not isinstance(cleaned[0], list):
            raise ValueError("Expected uris array")
        url = str(cleaned[0][0])
        opts = self._parse_options(cleaned[1] if len(cleaned) > 1 and isinstance(cleaned[1], dict) else {})
        task = await self.manager.add(url, opts)
        return task.task_id

    async def _m_add_torrent(self, params: Any) -> dict[str, Any]:
        if isinstance(params, dict):
            torrent_src = params.get("torrent") or params.get("path")
            if not torrent_src:
                raise ValueError("Missing 'torrent' parameter")
            opt_data = params.get("options") if isinstance(params.get("options"), dict) else {
                k: v for k, v in params.items() if k not in ("torrent", "path")
            }
            opts = self._parse_options(opt_data)
        elif isinstance(params, list) and params:
            torrent_src = str(params[0])
            opts = self._parse_options(params[1] if len(params) > 1 and isinstance(params[1], dict) else {})
        else:
            raise ValueError("Invalid params for dl.add_torrent")
        task = await self.manager.add_torrent(torrent_src, opts)
        return self._serialize_task(task)

    async def _m_aria2_add_torrent(self, params: Any) -> str:
        cleaned = self._strip_secret(params)
        if not isinstance(cleaned, list) or not cleaned:
            raise ValueError("Expected base64 torrent string")
        opts = self._parse_options(cleaned[2] if len(cleaned) > 2 and isinstance(cleaned[2], dict) else {})
        task = await self.manager.add_torrent(str(cleaned[0]), opts)
        return task.task_id

    async def _m_inspect(self, params: Any) -> list[dict[str, Any]]:
        if isinstance(params, dict):
            target = params.get("url") or params.get("target")
            if not target:
                raise ValueError("Missing 'url' parameter")
            opts = self._parse_options(params.get("options") or {
                k: v for k, v in params.items() if k not in ("url", "target")
            })
        elif isinstance(params, list) and params:
            target = str(params[0])
            opts = self._parse_options(params[1] if len(params) > 1 and isinstance(params[1], dict) else {})
        else:
            raise ValueError("Invalid params for dl.inspect")
        files = await self.manager.inspect(target, opts)
        return [f.model_dump(mode="json") for f in files]

    async def _m_get_files(self, params: Any) -> list[dict[str, Any]]:
        task_id = self._extract_task_id(params)
        return [f.model_dump(mode="json") for f in self.manager.get_files(task_id)]

    async def _m_select_files(self, params: Any) -> dict[str, Any]:
        if isinstance(params, dict):
            task_id = params.get("task_id") or params.get("gid")
            if not task_id:
                raise ValueError("Missing 'task_id'")
            task = await self.manager.select_files(
                str(task_id),
                select_files=params.get("select_files"),
                include_pattern=params.get("include_pattern"),
                exclude_pattern=params.get("exclude_pattern"),
                resume_if_waiting=bool(params.get("resume", True)),
            )
            return self._serialize_task(task)
        if isinstance(params, list) and len(params) >= 2:
            task = await self.manager.select_files(str(params[0]), select_files=str(params[1]))
            return self._serialize_task(task)
        raise ValueError("Invalid params for dl.select_files")

    async def _m_aria2_change_option(self, params: Any) -> str:
        cleaned = self._strip_secret(params)
        if not isinstance(cleaned, list) or len(cleaned) < 2 or not isinstance(cleaned[1], dict):
            raise ValueError("Expected [gid, options]")
        gid = str(cleaned[0])
        opt = cleaned[1]
        await self.manager.select_files(
            gid,
            select_files=opt.get("select-file") or opt.get("select_files"),
            include_pattern=opt.get("include_pattern"),
            exclude_pattern=opt.get("exclude_pattern"),
        )
        return "OK"

    def _extract_task_id(self, params: Any) -> str:
        cleaned = self._strip_secret(params)
        if isinstance(cleaned, dict):
            tid = cleaned.get("task_id") or cleaned.get("gid")
            if tid:
                return str(tid)
        elif isinstance(cleaned, list) and cleaned:
            return str(cleaned[0])
        raise ValueError("Missing 'task_id'")

    async def _m_status(self, params: Any) -> dict[str, Any]:
        return self._serialize_task(self.manager.get(self._extract_task_id(params)))

    async def _m_list(self, params: Any) -> list[dict[str, Any]]:
        status_filter = None
        if isinstance(params, dict) and params.get("status"):
            status_filter = DownloadStatus(params["status"])
        return [self._serialize_task(t) for t in self.manager.list(status_filter)]

    async def _m_aria2_tell_active(self, params: Any) -> list[dict[str, Any]]:
        return [self._serialize_task(t) for t in self.manager.list(DownloadStatus.DOWNLOADING)]

    async def _m_pause(self, params: Any) -> dict[str, Any]:
        return self._serialize_task(await self.manager.pause(self._extract_task_id(params)))

    async def _m_resume(self, params: Any) -> dict[str, Any]:
        return self._serialize_task(await self.manager.resume(self._extract_task_id(params)))

    async def _m_cancel(self, params: Any) -> dict[str, Any]:
        delete_files = bool(params.get("delete_files", False)) if isinstance(params, dict) else False
        return self._serialize_task(
            await self.manager.cancel(self._extract_task_id(params), delete_files=delete_files)
        )

    async def _m_remove(self, params: Any) -> bool:
        delete_files = bool(params.get("delete_files", False)) if isinstance(params, dict) else False
        return await self.manager.remove(self._extract_task_id(params), delete_files=delete_files)

    async def _m_stats(self, params: Any) -> dict[str, Any]:
        return self.manager.stats().model_dump(mode="json")

    async def _m_shutdown(self, params: Any) -> str:
        self._shutdown_event.set()
        return "OK"
