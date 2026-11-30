"""Pixeldrain single-file (/u/<id>) and multi-file album (/l/<id>) resolver."""

from __future__ import annotations

import re
from urllib.parse import urlparse

import aiohttp

from aio_dl.engines.base import BaseResolverEngine
from aio_dl.engines.http import DEFAULT_USER_AGENT
from aio_dl.models import DownloadTask, ResolvedItem, SourceType


class PixeldrainEngine(BaseResolverEngine):
    """Resolver for Pixeldrain files and lists."""

    source_type = SourceType.PIXELDRAIN

    _FILE_RE = re.compile(r"pixeldrain\.com/u/([a-zA-Z0-9_-]+)")
    _LIST_RE = re.compile(r"pixeldrain\.com/l/([a-zA-Z0-9_-]+)")

    @classmethod
    def can_handle(cls, target: str) -> bool:
        if not target.lower().startswith(("http://", "https://")):
            return False
        host = urlparse(target).netloc.lower()
        return host in ("pixeldrain.com", "www.pixeldrain.com")

    async def resolve(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
    ) -> list[ResolvedItem]:
        headers = {"User-Agent": DEFAULT_USER_AGENT}
        file_m = self._FILE_RE.search(task.url)
        if file_m:
            fid = file_m.group(1)
            info_url = f"https://pixeldrain.com/api/file/{fid}/info"
            async with session.get(info_url, headers=headers) as resp:
                resp.raise_for_status()
                info = await resp.json()
            return [
                ResolvedItem(
                    index=1,
                    url=f"https://pixeldrain.com/api/file/{fid}?download",
                    filename=info.get("name") or f"{fid}.bin",
                    total_bytes=int(info["size"]) if info.get("size") is not None else None,
                )
            ]

        list_m = self._LIST_RE.search(task.url)
        if list_m:
            lid = list_m.group(1)
            list_url = f"https://pixeldrain.com/api/list/{lid}"
            async with session.get(list_url, headers=headers) as resp:
                resp.raise_for_status()
                data = await resp.json()
            title = data.get("title") or f"pixeldrain_{lid}"
            task.name = task.name or title
            items: list[ResolvedItem] = []
            for idx, f in enumerate(data.get("files") or [], start=1):
                fid = f["id"]
                items.append(
                    ResolvedItem(
                        index=idx,
                        url=f"https://pixeldrain.com/api/file/{fid}?download",
                        filename=f.get("name") or f"{fid}.bin",
                        subfolder=title,
                        total_bytes=int(f["size"]) if f.get("size") is not None else None,
                    )
                )
            return items

        raise ValueError(f"Unsupported Pixeldrain URL format: {task.url}")
