"""Gofile.io async resolver supporting guest tokens, dynamic X-Website-Token, passwords, and recursive folders."""

from __future__ import annotations

import hashlib
import re
import time
from typing import Any, Optional
from urllib.parse import urlencode, urlparse

import aiohttp

from aio_dl.engines.base import BaseResolverEngine
from aio_dl.engines.http import DEFAULT_USER_AGENT
from aio_dl.models import DownloadTask, ResolvedItem, SourceType

DEFAULT_GOFILE_SALT = "12af056dacea0b"
DEFAULT_GOFILE_LANG = "en-US"


class GofileEngine(BaseResolverEngine):
    """Resolver for Gofile.io public links and password-protected folders."""

    source_type = SourceType.GOFILE
    _ID_RE = re.compile(r"gofile\.io/d/([a-zA-Z0-9_-]+)")

    @classmethod
    def can_handle(cls, target: str) -> bool:
        if not target.lower().startswith(("http://", "https://")):
            return False
        host = urlparse(target).netloc.lower()
        return host in ("gofile.io", "www.gofile.io")

    @classmethod
    def extract_id(cls, url: str) -> str:
        m = cls._ID_RE.search(url)
        if not m:
            raise ValueError(f"Could not extract Gofile content ID from: {url}")
        return m.group(1)

    @staticmethod
    def generate_website_token(
        token: str,
        user_agent: str = DEFAULT_USER_AGENT,
        language: str = DEFAULT_GOFILE_LANG,
        salt: str = DEFAULT_GOFILE_SALT,
        timestamp: Optional[float] = None,
    ) -> str:
        """Compute Gofile's dynamic X-Website-Token SHA-256 header."""
        ts = timestamp if timestamp is not None else time.time()
        time_bucket = str(int(ts // 14400))
        payload = f"{user_agent}::{language}::{token}::{time_bucket}::{salt}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    async def _create_guest_token(self, session: aiohttp.ClientSession) -> str:
        async with session.post(
            "https://api.gofile.io/accounts",
            headers={"User-Agent": DEFAULT_USER_AGENT},
        ) as resp:
            resp.raise_for_status()
            data = await resp.json()
        if data.get("status") != "ok":
            raise RuntimeError(f"Gofile account creation failed: {data}")
        return str(data["data"]["token"])

    async def _fetch_wt_salt(self, session: aiohttp.ClientSession) -> str:
        """Extract the current generateWT salt from Gofile's wt.obf.js, with fallback."""
        try:
            async with session.get(
                "https://gofile.io/js/wt.obf.js",
                headers={"User-Agent": DEFAULT_USER_AGENT},
            ) as resp:
                if resp.status == 200:
                    raw_js = await resp.text(errors="replace")
                    unescaped = re.sub(
                        r"\\x([0-9a-fA-F]{2})",
                        lambda m: chr(int(m.group(1), 16)),
                        raw_js,
                    )
                    m = re.search(
                        r"\+\s*['\"]::['\"]\s*\+\s*['\"]([0-9a-fA-F]{10,32})['\"]",
                        unescaped,
                    )
                    if m:
                        return m.group(1)
        except Exception:
            pass
        return DEFAULT_GOFILE_SALT

    async def _fetch_content_tree(
        self,
        session: aiohttp.ClientSession,
        content_id: str,
        token: str,
        wt: str,
        password: Optional[str],
        subfolder: str,
        items: list[ResolvedItem],
    ) -> None:
        query: dict[str, str] = {
            "page": "1",
            "pageSize": "1000",
            "sortField": "name",
            "sortDirection": "1",
        }
        if password:
            query["password"] = hashlib.sha256(password.encode("utf-8")).hexdigest()

        api_url = f"https://api.gofile.io/contents/{content_id}?{urlencode(query)}"
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Authorization": f"Bearer {token}",
            "X-Website-Token": wt,
            "X-BL": DEFAULT_GOFILE_LANG,
        }
        async with session.get(api_url, headers=headers) as resp:
            resp.raise_for_status()
            payload = await resp.json()

        if payload.get("status") != "ok":
            raise RuntimeError(f"Gofile API error for {content_id}: {payload.get('status')}")

        node = payload.get("data", {})
        if node.get("canAccess") is False:
            pw_status = node.get("passwordStatus") or node.get("password")
            if pw_status:
                raise PermissionError(
                    f"Gofile content {content_id} requires a valid --password ({pw_status})."
                )
            raise PermissionError(f"Gofile content {content_id} is not publicly accessible.")

        node_type = node.get("type")
        if node_type == "file":
            items.append(
                ResolvedItem(
                    index=len(items) + 1,
                    url=node["link"],
                    filename=node.get("name"),
                    subfolder=subfolder,
                    total_bytes=int(node["size"]) if node.get("size") is not None else None,
                    cookies={"accountToken": token},
                )
            )
            return

        folder_name = node.get("name") or content_id
        next_sub = f"{subfolder}/{folder_name}".strip("/") if subfolder else folder_name
        raw_children = node.get("children") or {}
        child_list: list[dict[str, Any]] = (
            list(raw_children.values())
            if isinstance(raw_children, dict)
            else list(raw_children)
        )
        for child in child_list:
            ctype = child.get("type")
            if ctype == "file" and child.get("link"):
                items.append(
                    ResolvedItem(
                        index=len(items) + 1,
                        url=child["link"],
                        filename=child.get("name"),
                        subfolder=next_sub,
                        total_bytes=int(child["size"]) if child.get("size") is not None else None,
                        cookies={"accountToken": token},
                    )
                )
            elif ctype == "folder" and child.get("id"):
                await self._fetch_content_tree(
                    session,
                    child["id"],
                    token,
                    wt,
                    password,
                    next_sub,
                    items,
                )

    async def resolve(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
    ) -> list[ResolvedItem]:
        content_id = self.extract_id(task.url)
        token = await self._create_guest_token(session)
        salt = await self._fetch_wt_salt(session)
        wt = self.generate_website_token(token, salt=salt)
        items: list[ResolvedItem] = []
        await self._fetch_content_tree(
            session,
            content_id,
            token,
            wt,
            task.options.password,
            "",
            items,
        )
        return items
