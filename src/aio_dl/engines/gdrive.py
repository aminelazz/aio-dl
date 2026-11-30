"""Google Drive public file & folder downloader with large-file virus-scan bypass."""

from __future__ import annotations

import html
import json
import re
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlencode, urlparse

import aiohttp

from aio_dl.engines.base import (
    BaseResolverEngine,
    DownloadCancelledError,
    DownloadPausedError,
    ProgressCallback,
    WaitingSelectionError,
)
from aio_dl.engines.http import DEFAULT_USER_AGENT
from aio_dl.models import (
    DownloadOptions,
    DownloadStatus,
    DownloadTask,
    ResolvedItem,
    SelectableFile,
    SourceType,
)
from aio_dl.selector import FileSelector


class GDriveEngine(BaseResolverEngine):
    """Resolver for Google Drive public shared files and folders."""

    source_type = SourceType.GDRIVE

    _FILE_PATTERNS = (
        re.compile(r"/file/d/([a-zA-Z0-9_-]+)"),
        re.compile(r"/document/d/([a-zA-Z0-9_-]+)"),
        re.compile(r"/spreadsheets/d/([a-zA-Z0-9_-]+)"),
        re.compile(r"/presentation/d/([a-zA-Z0-9_-]+)"),
    )
    _FOLDER_PATTERN = re.compile(r"/drive/(?:u/\d+/)?folders/([a-zA-Z0-9_-]+)")

    @classmethod
    def can_handle(cls, target: str) -> bool:
        if not target.lower().startswith(("http://", "https://")):
            return False
        host = urlparse(target).netloc.lower()
        return host in (
            "drive.google.com",
            "docs.google.com",
            "drive.usercontent.google.com",
        )

    @classmethod
    def extract_target(cls, url: str) -> tuple[str, str]:
        """Return ('file'|'folder', id) extracted from a Google Drive URL."""
        folder_match = cls._FOLDER_PATTERN.search(url)
        if folder_match:
            return "folder", folder_match.group(1)

        for pat in cls._FILE_PATTERNS:
            m = pat.search(url)
            if m:
                return "file", m.group(1)

        qs = parse_qs(urlparse(url).query)
        if "id" in qs and qs["id"]:
            return "file", qs["id"][0]

        raise ValueError(f"Could not extract Google Drive file or folder ID from: {url}")

    @staticmethod
    def parse_confirmation_form(html_text: str) -> Optional[str]:
        """Extract the confirmed download URL from Google Drive's virus-scan HTML warning."""
        form_match = re.search(
            r'<form[^>]+id=["\']download-form["\'][^>]*action=["\']([^"\']+)["\'][^>]*>(.*?)</form>',
            html_text,
            re.IGNORECASE | re.DOTALL,
        )
        if not form_match:
            return None

        action_url = html.unescape(form_match.group(1))
        form_body = form_match.group(2)
        params: dict[str, str] = {}
        for inp in re.finditer(r"<input\b([^>]+)>", form_body, re.IGNORECASE):
            attrs = inp.group(1)
            name_m = re.search(r'name=["\']([^"\']+)["\']', attrs, re.IGNORECASE)
            val_m = re.search(r'value=["\']([^"\']*)["\']', attrs, re.IGNORECASE)
            if name_m:
                params[html.unescape(name_m.group(1))] = (
                    html.unescape(val_m.group(1)) if val_m else ""
                )

        if not params:
            return action_url
        sep = "&" if "?" in action_url else "?"
        return f"{action_url}{sep}{urlencode(params)}"

    @staticmethod
    def _extract_title_from_html(html_text: str) -> Optional[str]:
        m = re.search(r'<span[^>]*class=["\']uc-name-size["\'][^>]*>\s*<a[^>]*>([^<]+)</a>', html_text)
        if m:
            return html.unescape(m.group(1).strip())
        title_m = re.search(r"<title>([^<]+)</title>", html_text, re.IGNORECASE)
        if title_m:
            raw = html.unescape(title_m.group(1).strip())
            if raw.endswith(" - Google Drive"):
                return raw[: -len(" - Google Drive")].strip()
        return None

    @staticmethod
    def parse_folder_items(html_text: str) -> list[tuple[str, str, Optional[int], str]]:
        """Extract (item_id, name, size_bytes, mime_type) tuples from Google Drive folder HTML."""
        items: list[tuple[str, str, Optional[int], str]] = []
        seen: set[str] = set()

        # Strategy 1: Hex-escaped window['_DRIVE_ivd'] JSON payload
        ivd_idx = html_text.find("_DRIVE_ivd")
        if ivd_idx != -1:
            end_script = html_text.find("</script>", ivd_idx)
            snippet = html_text[ivd_idx : end_script if end_script != -1 else ivd_idx + 500000]
            unescaped = re.sub(
                r"\\x([0-9a-fA-F]{2})",
                lambda m: chr(int(m.group(1), 16)),
                snippet,
            )
            unescaped = unescaped.replace(r"\/", "/")
            arr_start = unescaped.find("[[[")
            arr_end = unescaped.rfind("]]]")
            if arr_start != -1 and arr_end != -1 and arr_end > arr_start:
                try:
                    parsed = json.loads(unescaped[arr_start : arr_end + 3])
                    entries = parsed[0] if parsed and isinstance(parsed[0], list) else []
                    for entry in entries:
                        if not isinstance(entry, list) or len(entry) < 3 or not entry[0]:
                            continue
                        fid = str(entry[0])
                        if fid in seen:
                            continue
                        seen.add(fid)
                        name = str(entry[2])
                        mime = str(entry[3]) if len(entry) > 3 and entry[3] else ""
                        size_val = entry[13] if len(entry) > 13 else None
                        size_bytes = int(size_val) if isinstance(size_val, (int, float)) else None
                        items.append((fid, name, size_bytes, mime))
                except Exception:
                    pass

        # Strategy 2: embeddedfolderview flip-entry HTML
        if not items:
            for m in re.finditer(
                r'<div[^>]*class=["\']flip-entry["\'][^>]*id=["\']entry-([a-zA-Z0-9_-]+)["\'][^>]*>'
                r'.*?<a[^>]*href=["\']([^"\']+)["\'][^>]*>.*?<div[^>]*class=["\']flip-entry-title["\'][^>]*>([^<]+)</div>',
                html_text,
                re.DOTALL | re.IGNORECASE,
            ):
                fid = m.group(1)
                if fid in seen:
                    continue
                seen.add(fid)
                href = m.group(2)
                name = html.unescape(m.group(3).strip())
                mime = (
                    "application/vnd.google-apps.folder"
                    if "/folders/" in href
                    else ""
                )
                items.append((fid, name, None, mime))

        # Strategy 3: DOM elements carrying data-id (ignoring _gd) and nested label attributes
        if not items:
            for block in re.finditer(
                r'data-id=["\']([a-zA-Z0-9_-]{10,})["\'][^>]*>(.*?)(?=data-id=|</div>\s*</div>)',
                html_text,
                re.DOTALL,
            ):
                fid = block.group(1)
                if fid in seen or fid == "_gd":
                    continue
                snippet = block.group(2)
                name_m = re.search(
                    r'(?:aria-label|data-tooltip|title)=["\']([^"\']+)["\']',
                    snippet,
                )
                if name_m:
                    seen.add(fid)
                    items.append((fid, html.unescape(name_m.group(1).strip()), None, ""))

        # Strategy 4: Unescaped JSON tuples ["ID",["..."],"NAME"]
        if not items:
            for m in re.finditer(
                r'\[\s*["\']([a-zA-Z0-9_-]{20,})["\']\s*,\s*\[[^\]]*\]\s*,\s*["\']([^"\']+)["\']',
                html_text,
            ):
                fid, fname = m.group(1), html.unescape(m.group(2))
                if fid not in seen:
                    seen.add(fid)
                    items.append((fid, fname, None, ""))

        return items

    @classmethod
    def parse_folder_entries(cls, html_text: str) -> list[tuple[str, str]]:
        """Extract (file_id, file_name) tuples from a public Google Drive folder page."""
        return [(fid, name) for fid, name, _, _ in cls.parse_folder_items(html_text)]

    async def _list_folder_recursive(
        self,
        folder_id: str,
        session: aiohttp.ClientSession,
        subfolder: str = "",
        visited: Optional[set[str]] = None,
    ) -> tuple[str, list[tuple[str, str, Optional[int], str]]]:
        """List all files recursively inside a public Google Drive folder."""
        if visited is None:
            visited = set()
        if folder_id in visited:
            return subfolder or f"gdrive_{folder_id}", []
        visited.add(folder_id)

        headers = {"User-Agent": DEFAULT_USER_AGENT}
        folder_url = f"https://drive.google.com/drive/folders/{folder_id}"
        async with session.get(folder_url, headers=headers, allow_redirects=True) as resp:
            resp.raise_for_status()
            folder_html = await resp.text(errors="replace")

        folder_name = self._extract_title_from_html(folder_html) or f"gdrive_{folder_id}"
        raw_items = self.parse_folder_items(folder_html)

        if not raw_items:
            embed_url = f"https://drive.google.com/embeddedfolderview?id={folder_id}#list"
            async with session.get(embed_url, headers=headers, allow_redirects=True) as resp2:
                if resp2.status < 400:
                    embed_html = await resp2.text(errors="replace")
                    embed_title = self._extract_title_from_html(embed_html)
                    if embed_title:
                        folder_name = embed_title
                    raw_items = self.parse_folder_items(embed_html)

        cur_sub = f"{subfolder}/{folder_name}".strip("/") if subfolder else folder_name
        collected: list[tuple[str, str, Optional[int], str]] = []
        for item_id, item_name, size_bytes, mime in raw_items:
            if mime == "application/vnd.google-apps.folder":
                _, nested = await self._list_folder_recursive(
                    item_id, session, subfolder=cur_sub, visited=visited
                )
                collected.extend(nested)
            else:
                collected.append((item_id, item_name, size_bytes, cur_sub))
        return folder_name, collected

    async def inspect(
        self,
        target: str,
        session: aiohttp.ClientSession,
        options: DownloadOptions,
    ) -> list[SelectableFile]:
        kind, target_id = self.extract_target(target)
        if kind == "file":
            return await super().inspect(target, session, options)

        _, entries = await self._list_folder_recursive(target_id, session)
        if not entries:
            raise ValueError(
                f"No downloadable files found in Google Drive folder: https://drive.google.com/drive/folders/{target_id}"
            )
        files = [
            SelectableFile(
                index=idx,
                id=fid,
                name=fname,
                path=f"{sub}/{fname}" if sub else fname,
                size_bytes=size_bytes,
                selected=True,
            )
            for idx, (fid, fname, size_bytes, sub) in enumerate(entries, start=1)
        ]
        return FileSelector.apply_selection(files, options)

    async def _resolve_file(
        self,
        file_id: str,
        session: aiohttp.ClientSession,
        fallback_name: Optional[str] = None,
        subfolder: str = "",
        known_size: Optional[int] = None,
    ) -> ResolvedItem:
        uc_url = f"https://drive.google.com/uc?id={file_id}&export=download"
        headers = {"User-Agent": DEFAULT_USER_AGENT}

        async with session.get(uc_url, headers=headers, allow_redirects=True) as resp:
            resp_cookies = {k: v.value for k, v in resp.cookies.items()}
            cd = resp.headers.get("Content-Disposition", "")
            ct = resp.headers.get("Content-Type", "").lower()

            if "attachment" in cd.lower() or ("text/html" not in ct and resp.status == 200):
                cl = resp.headers.get("Content-Length")
                return ResolvedItem(
                    url=str(resp.url),
                    filename=fallback_name,
                    subfolder=subfolder,
                    total_bytes=int(cl) if cl and cl.isdigit() else known_size,
                    cookies=resp_cookies,
                )

            body = await resp.text(errors="replace")

        confirmed_url = self.parse_confirmation_form(body)
        if not confirmed_url:
            for k, v in resp_cookies.items():
                if k.startswith("download_warning"):
                    confirmed_url = f"{uc_url}&confirm={v}"
                    break
        if not confirmed_url:
            confirmed_url = (
                f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
            )

        extracted_name = self._extract_title_from_html(body) or fallback_name
        return ResolvedItem(
            url=confirmed_url,
            filename=extracted_name,
            subfolder=subfolder,
            total_bytes=known_size,
            cookies=resp_cookies,
        )

    async def resolve(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
    ) -> list[ResolvedItem]:
        kind, target_id = self.extract_target(task.url)
        if kind == "file":
            item = await self._resolve_file(target_id, session, fallback_name=task.options.filename)
            if item.filename and not task.name:
                task.name = item.filename
            return [item]

        folder_name, entries = await self._list_folder_recursive(target_id, session)
        task.name = task.name or folder_name
        if not entries:
            raise ValueError(
                f"No downloadable files found in Google Drive folder: https://drive.google.com/drive/folders/{target_id}"
            )

        items: list[ResolvedItem] = []
        for idx, (fid, fname, known_size, sub) in enumerate(entries, start=1):
            item = await self._resolve_file(
                fid,
                session,
                fallback_name=fname,
                subfolder=sub,
                known_size=known_size,
            )
            item.index = idx
            items.append(item)
        return items

    async def download(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
        on_progress: ProgressCallback,
    ) -> Path:
        kind, target_id = self.extract_target(task.url)
        if kind == "file":
            return await super().download(task, session, on_progress)

        self._paused_tasks.discard(task.task_id)
        self._cancelled_tasks.discard(task.task_id)

        task.status = DownloadStatus.RESOLVING
        task.touch()
        await on_progress(task)

        folder_name, entries = await self._list_folder_recursive(target_id, session)
        if not entries:
            raise ValueError(
                f"No downloadable files found in Google Drive folder: https://drive.google.com/drive/folders/{target_id}"
            )
        task.name = task.name or folder_name

        if not task.files:
            task.files = [
                SelectableFile(
                    index=idx,
                    id=fid,
                    name=fname,
                    path=f"{sub}/{fname}" if sub else fname,
                    size_bytes=size_bytes,
                    selected=True,
                )
                for idx, (fid, fname, size_bytes, sub) in enumerate(entries, start=1)
            ]
            FileSelector.apply_selection(task.files, task.options)

        if task.options.pause_for_selection and not task.metadata.get("selection_confirmed"):
            task.status = DownloadStatus.WAITING_SELECTION
            task.touch()
            await on_progress(task)
            raise WaitingSelectionError("Waiting for Google Drive folder selection")

        selected_indices = {f.index for f in task.files if f.selected}
        selected_entries = [
            (idx, entry)
            for idx, entry in enumerate(entries, start=1)
            if idx in selected_indices
        ]
        if not selected_entries:
            raise ValueError("No files selected for download.")

        known_sizes = [e[2] for _, e in selected_entries if e[2] is not None]
        if len(known_sizes) == len(selected_entries):
            task.total_bytes = sum(known_sizes)

        base_dir = Path(task.options.output_dir)
        base_dir.mkdir(parents=True, exist_ok=True)
        task.status = DownloadStatus.DOWNLOADING
        task.touch()
        await on_progress(task)

        completed_offset = 0
        last_output_path = base_dir

        for idx, (fid, fname, known_size, sub) in selected_entries:
            if task.task_id in self._cancelled_tasks:
                raise DownloadCancelledError("Download cancelled")
            if task.task_id in self._paused_tasks:
                raise DownloadPausedError("Download paused")

            item = await self._resolve_file(
                fid,
                session,
                fallback_name=fname,
                subfolder=sub,
                known_size=known_size,
            )
            if len(selected_entries) == 1 and task.options.filename:
                item.filename = task.options.filename

            item_dir = base_dir / item.subfolder if item.subfolder else base_dir
            item_dir.mkdir(parents=True, exist_ok=True)
            item_options = task.options.model_copy(
                update={
                    "output_dir": str(item_dir),
                    "filename": item.filename,
                    "headers": {**task.options.headers, **item.headers},
                    "cookies": {**task.options.cookies, **item.cookies},
                }
            )
            sub_task = DownloadTask(
                task_id=f"{task.task_id}_item_{idx}",
                url=item.url,
                name=item.filename or fname,
                source_type=SourceType.HTTP,
                options=item_options,
            )

            async def _relay_progress(st: DownloadTask) -> None:
                if task.task_id in self._cancelled_tasks:
                    await self.http_engine.cancel(sub_task)
                    return
                if task.task_id in self._paused_tasks:
                    await self.http_engine.pause(sub_task)
                    return
                task.downloaded_bytes = completed_offset + st.downloaded_bytes
                task.speed_bps = st.speed_bps
                task.connections = st.connections
                if task.total_bytes and task.speed_bps > 0:
                    remaining = max(0, task.total_bytes - task.downloaded_bytes)
                    task.eta_seconds = remaining / task.speed_bps
                task.touch()
                await on_progress(task)

            last_output_path = await self.http_engine.download(sub_task, session, _relay_progress)
            completed_offset += sub_task.total_bytes or sub_task.downloaded_bytes
            task.downloaded_bytes = completed_offset

        return last_output_path if len(selected_entries) == 1 else base_dir
