"""MediaFire single-file and public folder resolver."""

from __future__ import annotations

import base64
import html
import re
from typing import Optional
from urllib.parse import urlparse

import aiohttp

from aio_dl.engines.base import BaseResolverEngine
from aio_dl.engines.http import DEFAULT_USER_AGENT
from aio_dl.models import DownloadTask, ResolvedItem, SourceType


class MediafireEngine(BaseResolverEngine):
    """Resolver for MediaFire single files (including scrambled URLs) and folders."""

    source_type = SourceType.MEDIAFIRE
    _FOLDER_RE = re.compile(r"mediafire\.com/folder/([a-zA-Z0-9,_-]+)")

    @classmethod
    def can_handle(cls, target: str) -> bool:
        if not target.lower().startswith(("http://", "https://")):
            return False
        host = urlparse(target).netloc.lower()
        return host in ("mediafire.com", "www.mediafire.com")

    @staticmethod
    def extract_direct_link(html_text: str) -> tuple[str, Optional[str]]:
        """Extract direct MediaFire download URL from data-scrambled-url or #downloadButton."""
        scrambled_m = re.search(r'data-scrambled-url=["\']([^"\']+)["\']', html_text, re.I)
        if scrambled_m:
            decoded = base64.b64decode(scrambled_m.group(1)).decode("utf-8")
            return decoded, None

        btn_m = re.search(
            r'<a[^>]*id=["\']downloadButton["\'][^>]*href=["\'](https?://[^"\']+)["\']',
            html_text,
            re.I,
        )
        if not btn_m:
            btn_m = re.search(
                r'href=["\'](https?://download\d*\.mediafire\.com/[^"\']+)["\']',
                html_text,
                re.I,
            )
        if not btn_m:
            raise ValueError("Could not find MediaFire direct download link")

        direct_url = html.unescape(btn_m.group(1))
        name_m = re.search(r'<div[^>]*class=["\']dl-btn-label["\'][^>]*title=["\']([^"\']+)["\']', html_text, re.I)
        filename = html.unescape(name_m.group(1).strip()) if name_m else None
        return direct_url, filename

    async def _resolve_single_file(
        self,
        url: str,
        session: aiohttp.ClientSession,
        fallback_name: Optional[str] = None,
        subfolder: str = "",
        total_bytes: Optional[int] = None,
    ) -> ResolvedItem:
        async with session.get(url, headers={"User-Agent": DEFAULT_USER_AGENT}) as resp:
            resp.raise_for_status()
            page_html = await resp.text(errors="replace")
        direct_url, parsed_name = self.extract_direct_link(page_html)
        return ResolvedItem(
            url=direct_url,
            filename=parsed_name or fallback_name,
            subfolder=subfolder,
            total_bytes=total_bytes,
        )

    async def resolve(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
    ) -> list[ResolvedItem]:
        folder_m = self._FOLDER_RE.search(task.url)
        if not folder_m:
            return [await self._resolve_single_file(task.url, session)]

        folder_key = folder_m.group(1).split(",")[0]
        api_url = (
            "https://www.mediafire.com/api/1.4/folder/get_content.php"
            f"?content_type=files&folder_key={folder_key}&response_format=json"
        )
        async with session.get(api_url, headers={"User-Agent": DEFAULT_USER_AGENT}) as resp:
            resp.raise_for_status()
            data = await resp.json()

        files = data.get("response", {}).get("folder_content", {}).get("files", [])
        if not files:
            raise ValueError(f"No files found in MediaFire folder {folder_key}")

        folder_label = f"mediafire_{folder_key}"
        task.name = task.name or folder_label
        items: list[ResolvedItem] = []
        for idx, entry in enumerate(files, start=1):
            normal_link = entry.get("links", {}).get("normal_download")
            if not normal_link:
                continue
            size = entry.get("size")
            item = await self._resolve_single_file(
                normal_link,
                session,
                fallback_name=entry.get("filename"),
                subfolder=folder_label,
                total_bytes=int(size) if size and str(size).isdigit() else None,
            )
            item.index = idx
            items.append(item)
        return items
