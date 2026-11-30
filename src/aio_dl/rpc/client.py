"""Async JSON-RPC 2.0 HTTP and WebSocket client."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any, Optional

import aiohttp

from aio_dl.rpc.protocol import JsonRpcRequest


class JsonRpcClientError(RuntimeError):
    """Raised when the JSON-RPC 2.0 server returns an error object."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"JSON-RPC Error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


class JsonRpcClient:
    """Async client for communicating with a running aio-dl JSON-RPC 2.0 daemon."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:6801",
        secret: Optional[str] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.secret = secret
        self._req_id = 0
        self._session: Optional[aiohttp.ClientSession] = None

    async def __aenter__(self) -> JsonRpcClient:
        await self._ensure_session()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.close()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    def _headers(self) -> dict[str, str]:
        if self.secret:
            return {"Authorization": f"Bearer {self.secret}"}
        return {}

    async def call(self, method: str, params: Any = None) -> Any:
        """Execute a single JSON-RPC 2.0 call over HTTP POST /jsonrpc."""
        session = await self._ensure_session()
        self._req_id += 1
        req = JsonRpcRequest(method=method, params=params, id=self._req_id)
        async with session.post(
            f"{self.base_url}/jsonrpc",
            json=req.model_dump(exclude_none=True),
            headers=self._headers(),
        ) as resp:
            resp.raise_for_status()
            data = await resp.json()
        if "error" in data and data["error"] is not None:
            err = data["error"]
            raise JsonRpcClientError(err["code"], err["message"], err.get("data"))
        return data.get("result")

    async def batch(self, calls: list[tuple[str, Any]]) -> list[Any]:
        """Execute a batch of JSON-RPC 2.0 calls in a single HTTP POST."""
        session = await self._ensure_session()
        payload = []
        for method, params in calls:
            self._req_id += 1
            payload.append(
                JsonRpcRequest(method=method, params=params, id=self._req_id).model_dump(
                    exclude_none=True
                )
            )
        async with session.post(
            f"{self.base_url}/jsonrpc",
            json=payload,
            headers=self._headers(),
        ) as resp:
            resp.raise_for_status()
            items = await resp.json()
        return [item.get("result") for item in items]

    async def add(self, url: str, **options: Any) -> dict[str, Any]:
        return await self.call("dl.add", {"url": url, "options": options})

    async def inspect(self, url: str, **options: Any) -> list[dict[str, Any]]:
        return await self.call("dl.inspect", {"url": url, "options": options})

    async def get_files(self, task_id: str) -> list[dict[str, Any]]:
        return await self.call("dl.get_files", {"task_id": task_id})

    async def select_files(
        self,
        task_id: str,
        select_files: Optional[str] = None,
        include_pattern: Optional[str] = None,
        exclude_pattern: Optional[str] = None,
        resume: bool = True,
    ) -> dict[str, Any]:
        return await self.call(
            "dl.select_files",
            {
                "task_id": task_id,
                "select_files": select_files,
                "include_pattern": include_pattern,
                "exclude_pattern": exclude_pattern,
                "resume": resume,
            },
        )

    async def status(self, task_id: str) -> dict[str, Any]:
        return await self.call("dl.status", {"task_id": task_id})

    async def list(self, status: Optional[str] = None) -> list[dict[str, Any]]:
        return await self.call("dl.list", {"status": status} if status else {})

    async def pause(self, task_id: str) -> dict[str, Any]:
        return await self.call("dl.pause", {"task_id": task_id})

    async def resume(self, task_id: str) -> dict[str, Any]:
        return await self.call("dl.resume", {"task_id": task_id})

    async def cancel(self, task_id: str, delete_files: bool = False) -> dict[str, Any]:
        return await self.call("dl.cancel", {"task_id": task_id, "delete_files": delete_files})

    async def stats(self) -> dict[str, Any]:
        return await self.call("dl.stats", {})

    async def shutdown(self) -> str:
        return await self.call("dl.shutdown", {})

    async def subscribe_events(self) -> AsyncIterator[dict[str, Any]]:
        """Connect to /ws and yield JSON-RPC 2.0 event notifications in real time."""
        session = await self._ensure_session()
        ws_url = self.base_url.replace("http://", "ws://").replace("https://", "wss://") + "/ws"
        if self.secret:
            ws_url += f"?secret={self.secret}"
        async with session.ws_connect(ws_url, headers=self._headers()) as ws:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    yield json.loads(msg.data)
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                    break
