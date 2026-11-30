"""Buzzheavier and FuckingFast async resolvers."""

from __future__ import annotations

import html
import re
from typing import Optional
from urllib.parse import urljoin, urlparse

import aiohttp

from aio_dl.engines.base import BaseResolverEngine
from aio_dl.engines.http import DEFAULT_USER_AGENT
from aio_dl.models import DownloadTask, ResolvedItem, SourceType


class BuzzheavierEngine(BaseResolverEngine):
    """Resolver for Buzzheavier (buzzheavier.com / bzzhr.co / buzzheavier.org) and FuckingFast."""

    source_type = SourceType.BUZZHEAVIER

    _BUZZ_HOSTS = ("buzzheavier.com", "www.buzzheavier.com", "bzzhr.co", "buzzheavier.org")
    _FF_HOSTS = ("fuckingfast.co", "www.fuckingfast.co")

    @classmethod
    def can_handle(cls, target: str) -> bool:
        if not target.lower().startswith(("http://", "https://")):
            return False
        host = urlparse(target).netloc.lower()
        return host in cls._BUZZ_HOSTS or host in cls._FF_HOSTS

    @staticmethod
    def parse_fuckingfast_html(html_text: str) -> tuple[str, Optional[str]]:
        """Extract direct /dl/ URL and optional filename from a FuckingFast page."""
        dl_match = re.search(r'window\.open\(\s*["\'](https?://fuckingfast\.co/dl/[^"\']+)["\']', html_text)
        if not dl_match:
            dl_match = re.search(r'href=["\'](https?://fuckingfast\.co/dl/[^"\']+)["\']', html_text)
        if not dl_match:
            raise ValueError("Could not locate direct download link on FuckingFast page")

        title_match = re.search(r"<meta\s+name=[\"']title[\"']\s+content=[\"']([^\"']+)[\"']", html_text, re.I)
        if not title_match:
            title_match = re.search(r"<title>([^<]+)</title>", html_text, re.I)
        filename = html.unescape(title_match.group(1).strip()) if title_match else None
        return html.unescape(dl_match.group(1)), filename

    async def _resolve_buzzheavier(
        self,
        url: str,
        session: aiohttp.ClientSession,
    ) -> ResolvedItem:
        parsed = urlparse(url)
        base_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
        if base_url.endswith("/download"):
            page_url = base_url[: -len("/download")]
            dl_endpoint = base_url
        else:
            page_url = base_url
            dl_endpoint = f"{base_url}/download"

        filename: Optional[str] = None
        async with session.get(page_url, headers={"User-Agent": DEFAULT_USER_AGENT}) as page_resp:
            if page_resp.status < 400:
                page_html = await page_resp.text(errors="replace")
                title_m = re.search(r"<title>([^<]+)</title>", page_html, re.IGNORECASE)
                if title_m:
                    cand = html.unescape(title_m.group(1).strip())
                    if cand and "buzzheavier" not in cand.lower():
                        filename = cand

        hx_headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "HX-Request": "true",
            "HX-Current-URL": page_url,
            "Referer": page_url,
        }
        async with session.get(dl_endpoint, headers=hx_headers, allow_redirects=False) as resp:
            hx_redirect = resp.headers.get("hx-redirect") or resp.headers.get("HX-Redirect")
            if not hx_redirect:
                hx_redirect = resp.headers.get("Location")
            if not hx_redirect:
                raise ValueError(f"Buzzheavier did not return an hx-redirect header (status {resp.status})")

        direct_url = urljoin(page_url, hx_redirect)
        return ResolvedItem(url=direct_url, filename=filename)

    async def _resolve_fuckingfast(
        self,
        url: str,
        session: aiohttp.ClientSession,
    ) -> ResolvedItem:
        async with session.get(url, headers={"User-Agent": DEFAULT_USER_AGENT}) as resp:
            resp.raise_for_status()
            page_html = await resp.text(errors="replace")

        direct_url, filename = self.parse_fuckingfast_html(page_html)
        return ResolvedItem(url=direct_url, filename=filename)

    async def resolve(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
    ) -> list[ResolvedItem]:
        host = urlparse(task.url).netloc.lower()
        if host in self._FF_HOSTS:
            item = await self._resolve_fuckingfast(task.url, session)
        else:
            item = await self._resolve_buzzheavier(task.url, session)
        return [item]
