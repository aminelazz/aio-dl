"""1Fichier and KrakenFiles async link resolvers."""

from __future__ import annotations

import html
import re
from urllib.parse import urljoin, urlparse

import aiohttp

from aio_dl.engines.base import BaseResolverEngine
from aio_dl.engines.http import DEFAULT_USER_AGENT
from aio_dl.models import DownloadTask, ResolvedItem, SourceType


class FileHostEngine(BaseResolverEngine):
    """Resolver for 1Fichier and KrakenFiles."""

    source_type = SourceType.FILEHOST

    _1FICHIER_HOSTS = ("1fichier.com", "www.1fichier.com")
    _KRAKEN_HOSTS = ("krakenfiles.com", "www.krakenfiles.com")

    @classmethod
    def can_handle(cls, target: str) -> bool:
        if not target.lower().startswith(("http://", "https://")):
            return False
        host = urlparse(target).netloc.lower()
        return host in cls._1FICHIER_HOSTS or host in cls._KRAKEN_HOSTS

    @staticmethod
    def parse_1fichier_download_link(html_text: str) -> str:
        """Extract the signed direct download URL from 1Fichier POST response HTML."""
        m = re.search(
            r'<a[^>]*class=["\'][^"\']*ok\s+btn-general[^"\']*["\'][^>]*href=["\'](https?://[^"\']+)["\']',
            html_text,
            re.IGNORECASE,
        )
        if not m:
            m = re.search(
                r'href=["\'](https?://[a-z0-9.-]*1fichier\.com/c\d+[^"\']*)["\']',
                html_text,
                re.IGNORECASE,
            )
        if not m:
            raise ValueError("Could not extract 1Fichier direct download link")
        return html.unescape(m.group(1))

    @staticmethod
    def parse_kraken_form(html_text: str) -> tuple[str, str]:
        """Extract (action_path, dl_token) from a KrakenFiles HTML page."""
        action_m = re.search(r'<form[^>]*id=["\']dl-form["\'][^>]*action=["\']([^"\']+)["\']', html_text, re.I)
        if not action_m:
            action_m = re.search(r'action=["\'](/download/[^"\']+)["\']', html_text, re.I)
        token_m = re.search(r'id=["\']dl-token["\'][^>]*value=["\']([^"\']+)["\']', html_text, re.I)
        if not token_m:
            token_m = re.search(r'name=["\']token["\'][^>]*value=["\']([^"\']+)["\']', html_text, re.I)
        if not action_m or not token_m:
            raise ValueError("Could not parse KrakenFiles download form or token")
        return html.unescape(action_m.group(1)), html.unescape(token_m.group(1))

    async def _resolve_1fichier(
        self,
        url: str,
        task: DownloadTask,
        session: aiohttp.ClientSession,
    ) -> ResolvedItem:
        form_data = {"dl_no_ssl": "on", "dlinline": "on"}
        if task.options.password:
            form_data["pass"] = task.options.password

        headers = {"User-Agent": DEFAULT_USER_AGENT, "Referer": url}
        async with session.post(url, data=form_data, headers=headers) as resp:
            resp.raise_for_status()
            body = await resp.text(errors="replace")

        direct_url = self.parse_1fichier_download_link(body)
        return ResolvedItem(url=direct_url, max_connections=1)

    async def _resolve_krakenfiles(
        self,
        url: str,
        session: aiohttp.ClientSession,
    ) -> ResolvedItem:
        headers = {"User-Agent": DEFAULT_USER_AGENT}
        async with session.get(url, headers=headers) as resp:
            resp.raise_for_status()
            page_html = await resp.text(errors="replace")

        action_path, dl_token = self.parse_kraken_form(page_html)
        post_url = urljoin(url, action_path)
        post_headers = {
            **headers,
            "Referer": url,
            "X-Requested-With": "XMLHttpRequest",
        }
        async with session.post(post_url, data={"token": dl_token}, headers=post_headers) as resp:
            resp.raise_for_status()
            payload = await resp.json()

        direct_url = payload.get("url")
        if not direct_url:
            raise ValueError(f"KrakenFiles did not return a download URL: {payload}")
        return ResolvedItem(url=direct_url, headers={"Referer": url})

    async def resolve(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
    ) -> list[ResolvedItem]:
        host = urlparse(task.url).netloc.lower()
        if host in self._KRAKEN_HOSTS:
            return [await self._resolve_krakenfiles(task.url, session)]
        return [await self._resolve_1fichier(task.url, task, session)]
