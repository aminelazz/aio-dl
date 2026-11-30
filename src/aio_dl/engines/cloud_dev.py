"""Cloud & developer host resolvers: Dropbox, OneDrive, GitHub (raw & releases), HuggingFace."""

from __future__ import annotations

import base64
import re
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import aiohttp

from aio_dl.engines.base import BaseResolverEngine
from aio_dl.engines.http import DEFAULT_USER_AGENT
from aio_dl.models import DownloadTask, ResolvedItem, SourceType


class CloudDevEngine(BaseResolverEngine):
    """Resolver for Dropbox, OneDrive, GitHub raw/releases, and HuggingFace files."""

    source_type = SourceType.CLOUD_DEV

    _GH_BLOB_RE = re.compile(r"^/([^/]+)/([^/]+)/blob/([^/]+)/(.*)$")
    _GH_RELEASE_RE = re.compile(r"^/([^/]+)/([^/]+)/releases(?:/tag/([^/]+)|/latest)?/?$")
    _HF_BLOB_RE = re.compile(r"^/(.+)/blob/([^/]+)/(.*)$")

    @classmethod
    def can_handle(cls, target: str) -> bool:
        if not target.lower().startswith(("http://", "https://")):
            return False
        parsed = urlparse(target)
        host = parsed.netloc.lower()
        if host in ("dropbox.com", "www.dropbox.com"):
            return True
        if host in ("1drv.ms", "onedrive.live.com"):
            return True
        if host in ("huggingface.co", "www.huggingface.co") and "/blob/" in parsed.path:
            return True
        if host in ("github.com", "www.github.com"):
            return bool(cls._GH_BLOB_RE.match(parsed.path) or cls._GH_RELEASE_RE.match(parsed.path))
        return False

    @staticmethod
    def transform_dropbox_url(url: str) -> str:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query, keep_blank_values=True)
        qs["dl"] = ["1"]
        new_query = urlencode(qs, doseq=True)
        return urlunparse(parsed._replace(query=new_query))

    @staticmethod
    def transform_huggingface_url(url: str) -> str:
        parsed = urlparse(url)
        m = CloudDevEngine._HF_BLOB_RE.match(parsed.path)
        if not m:
            return url
        repo, rev, path = m.group(1), m.group(2), m.group(3)
        qs = parse_qs(parsed.query, keep_blank_values=True)
        qs["download"] = ["true"]
        return urlunparse(
            parsed._replace(path=f"/{repo}/resolve/{rev}/{path}", query=urlencode(qs, doseq=True))
        )

    @staticmethod
    def encode_onedrive_share_token(share_url: str) -> str:
        encoded = base64.b64encode(share_url.encode("utf-8")).decode("ascii")
        token = encoded.rstrip("=").replace("/", "_").replace("+", "-")
        return f"u!{token}"

    async def _resolve_github_releases(
        self,
        owner: str,
        repo: str,
        tag: str | None,
        session: aiohttp.ClientSession,
        task: DownloadTask,
    ) -> list[ResolvedItem]:
        if tag:
            api_url = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}"
        else:
            api_url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"

        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/vnd.github+json",
        }
        async with session.get(api_url, headers=headers) as resp:
            resp.raise_for_status()
            release = await resp.json()

        release_tag = release.get("tag_name") or tag or "latest"
        task.name = task.name or f"{repo}-{release_tag}"
        assets = release.get("assets") or []
        if not assets:
            raise ValueError(f"No release assets found at {api_url}")

        items: list[ResolvedItem] = []
        for idx, asset in enumerate(assets, start=1):
            items.append(
                ResolvedItem(
                    index=idx,
                    url=asset["browser_download_url"],
                    filename=asset.get("name"),
                    subfolder=f"{repo}-{release_tag}",
                    total_bytes=int(asset["size"]) if asset.get("size") is not None else None,
                )
            )
        return items

    async def resolve(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
    ) -> list[ResolvedItem]:
        parsed = urlparse(task.url)
        host = parsed.netloc.lower()

        if host in ("dropbox.com", "www.dropbox.com"):
            return [ResolvedItem(url=self.transform_dropbox_url(task.url))]

        if host in ("huggingface.co", "www.huggingface.co"):
            return [ResolvedItem(url=self.transform_huggingface_url(task.url))]

        if host in ("1drv.ms", "onedrive.live.com"):
            share_token = self.encode_onedrive_share_token(task.url)
            api_url = f"https://api.onedrive.com/v1.0/shares/{share_token}/root/content"
            return [ResolvedItem(url=api_url)]

        if host in ("github.com", "www.github.com"):
            blob_m = self._GH_BLOB_RE.match(parsed.path)
            if blob_m:
                owner, repo, ref, file_path = blob_m.groups()
                raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{file_path}"
                return [ResolvedItem(url=raw_url, filename=file_path.split("/")[-1])]

            rel_m = self._GH_RELEASE_RE.match(parsed.path)
            if rel_m:
                owner, repo, tag = rel_m.groups()
                return await self._resolve_github_releases(owner, repo, tag, session, task)

        return [ResolvedItem(url=task.url)]
