"""Native async Mega.nz download engine with AES-CBC metadata & AES-CTR file decryption."""

from __future__ import annotations

import base64
import json
import re
import struct
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import aiofiles
import aiohttp
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from aio_dl.engines.base import (
    BaseEngine,
    DownloadCancelledError,
    DownloadPausedError,
    ProgressCallback,
    WaitingSelectionError,
)
from aio_dl.models import (
    DownloadOptions,
    DownloadStatus,
    DownloadTask,
    SelectableFile,
    SourceType,
)
from aio_dl.selector import FileSelector

MEGA_API_URL = "https://g.api.mega.co.nz/cs"


def base64_url_decode(data: str) -> bytes:
    """Decode Mega's unpadded Base64URL string."""
    padded = data + "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def str_to_a32(data: bytes) -> tuple[int, ...]:
    """Convert big-endian bytes (padded to 4-byte boundary) to uint32 tuple."""
    if len(data) % 4:
        data = data + b"\x00" * (4 - len(data) % 4)
    return struct.unpack(f">{len(data) // 4}I", data)


def a32_to_str(words: tuple[int, ...] | list[int]) -> bytes:
    """Convert uint32 sequence to big-endian bytes."""
    return struct.pack(f">{len(words)}I", *(w & 0xFFFFFFFF for w in words))


def unpack_file_key(key_b64: str) -> tuple[bytes, bytes]:
    """Unpack Mega 256-bit file key into (16-byte AES key, 16-byte initial CTR nonce)."""
    raw = base64_url_decode(key_b64)
    k = str_to_a32(raw)
    if len(k) == 4:
        return a32_to_str(k), b"\x00" * 16
    if len(k) < 8:
        raise ValueError("Invalid Mega file key length")
    aes_key = a32_to_str((k[0] ^ k[4], k[1] ^ k[5], k[2] ^ k[6], k[3] ^ k[7]))
    # CTR initial counter: [k4, k5, 0, 0] (big-endian 128-bit block counter)
    ctr_iv = a32_to_str((k[4], k[5], 0, 0))
    return aes_key, ctr_iv


def decrypt_node_key(encrypted_key_b64: str, master_key: bytes) -> tuple[bytes, bytes]:
    """Decrypt a Mega folder child node key using AES-128-ECB with the folder master key."""
    raw = base64_url_decode(encrypted_key_b64)
    cipher = Cipher(algorithms.AES(master_key), modes.ECB())
    decryptor = cipher.decryptor()
    dec = decryptor.update(raw) + decryptor.finalize()
    k = str_to_a32(dec)
    if len(k) == 4:
        return a32_to_str(k), b"\x00" * 16
    aes_key = a32_to_str((k[0] ^ k[4], k[1] ^ k[5], k[2] ^ k[6], k[3] ^ k[7]))
    ctr_iv = a32_to_str((k[4], k[5], 0, 0))
    return aes_key, ctr_iv


def decrypt_attr(at_b64: str, aes_key: bytes) -> dict[str, Any]:
    """Decrypt Mega's AES-128-CBC encoded attribute blob ('MEGA{...}')."""
    raw = base64_url_decode(at_b64)
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(b"\x00" * 16))
    decryptor = cipher.decryptor()
    plain = (decryptor.update(raw) + decryptor.finalize()).rstrip(b"\x00")
    text = plain.decode("utf-8", errors="replace")
    if text.startswith("MEGA"):
        text = text[4:]
    end_idx = text.rfind("}")
    if end_idx != -1:
        text = text[: end_idx + 1]
    return json.loads(text)


def advance_ctr_iv(base_iv: bytes, block_offset: int) -> bytes:
    """Increment the 128-bit big-endian CTR counter by block_offset blocks."""
    val = int.from_bytes(base_iv, "big") + block_offset
    return (val & ((1 << 128) - 1)).to_bytes(16, "big")


class MegaEngine(BaseEngine):
    """Native async Mega.nz file and selective folder downloader."""

    source_type = SourceType.MEGA

    _FILE_V2_RE = re.compile(r"mega\.(?:co\.)?nz/file/([a-zA-Z0-9_-]+)#([a-zA-Z0-9_-]+)")
    _FILE_V1_RE = re.compile(r"mega\.(?:co\.)?nz/#!([a-zA-Z0-9_-]+)!([a-zA-Z0-9_-]+)")
    _FOLDER_V2_RE = re.compile(r"mega\.(?:co\.)?nz/folder/([a-zA-Z0-9_-]+)#([a-zA-Z0-9_-]+)")
    _FOLDER_V1_RE = re.compile(r"mega\.(?:co\.)?nz/#F!([a-zA-Z0-9_-]+)!([a-zA-Z0-9_-]+)")

    def __init__(self, chunk_size: int = 64 * 1024) -> None:
        self.chunk_size = chunk_size
        self._seq = 1
        self._paused_tasks: set[str] = set()
        self._cancelled_tasks: set[str] = set()

    @classmethod
    def can_handle(cls, target: str) -> bool:
        if not target.lower().startswith(("http://", "https://")):
            return False
        host = urlparse(target).netloc.lower()
        return host in ("mega.nz", "www.mega.nz", "mega.co.nz", "www.mega.co.nz")

    @classmethod
    def parse_url(cls, url: str) -> tuple[str, str, str]:
        """Return ('file'|'folder', node_id, key_b64)."""
        for pat in (cls._FILE_V2_RE, cls._FILE_V1_RE):
            m = pat.search(url)
            if m:
                return "file", m.group(1), m.group(2)
        for pat in (cls._FOLDER_V2_RE, cls._FOLDER_V1_RE):
            m = pat.search(url)
            if m:
                return "folder", m.group(1), m.group(2)
        raise ValueError(f"Unsupported Mega.nz URL format: {url}")

    async def _api_call(
        self,
        session: aiohttp.ClientSession,
        payload: list[dict[str, Any]],
        folder_id: Optional[str] = None,
    ) -> Any:
        self._seq += 1
        url = f"{MEGA_API_URL}?id={self._seq}"
        if folder_id:
            url += f"&n={folder_id}"
        async with session.post(url, json=payload) as resp:
            resp.raise_for_status()
            data = await resp.json()
        if isinstance(data, int):
            raise RuntimeError(f"Mega API error code: {data}")
        if isinstance(data, list) and data and isinstance(data[0], int):
            raise RuntimeError(f"Mega API error code: {data[0]}")
        return data

    async def _resolve_folder_nodes(
        self,
        session: aiohttp.ClientSession,
        folder_id: str,
        key_b64: str,
    ) -> list[dict[str, Any]]:
        master_key = base64_url_decode(key_b64)[:16]
        res = await self._api_call(
            session,
            [{"a": "f", "c": 1, "r": 1}],
            folder_id=folder_id,
        )
        nodes = res[0].get("f", [])
        node_map: dict[str, dict[str, Any]] = {}
        for node in nodes:
            handle = node["h"]
            raw_key = node.get("k", "")
            enc_key_part = raw_key.split(":", 1)[-1] if ":" in raw_key else raw_key
            if not enc_key_part:
                continue
            aes_key, ctr_iv = decrypt_node_key(enc_key_part, master_key)
            attrs = decrypt_attr(node["a"], aes_key)
            node_map[handle] = {
                "handle": handle,
                "parent": node.get("p", ""),
                "type": node.get("t", 0),
                "name": attrs.get("n", handle),
                "size": int(node.get("s", 0) or 0),
                "aes_key": aes_key,
                "ctr_iv": ctr_iv,
            }

        def _build_rel_path(handle: str) -> str:
            parts: list[str] = []
            cur: Optional[str] = handle
            visited: set[str] = set()
            while cur and cur in node_map and cur not in visited:
                visited.add(cur)
                n = node_map[cur]
                parts.append(n["name"])
                cur = n["parent"]
            return "/".join(reversed(parts))

        files: list[dict[str, Any]] = []
        for handle, info in node_map.items():
            if info["type"] == 0:
                info["rel_path"] = _build_rel_path(handle)
                files.append(info)
        files.sort(key=lambda item: item["rel_path"].lower())
        return files

    async def inspect(
        self,
        target: str,
        session: aiohttp.ClientSession,
        options: DownloadOptions,
    ) -> list[SelectableFile]:
        kind, node_id, key_b64 = self.parse_url(target)
        if kind == "file":
            aes_key, _ = unpack_file_key(key_b64)
            res = await self._api_call(session, [{"a": "g", "g": 1, "p": node_id}])
            info = res[0]
            attrs = decrypt_attr(info["at"], aes_key)
            name = options.filename or attrs.get("n", f"{node_id}.bin")
            size = int(info.get("s", 0) or 0)
            return [
                SelectableFile(
                    index=1,
                    id=node_id,
                    name=name,
                    path=name,
                    size_bytes=size,
                    selected=True,
                )
            ]

        folder_files = await self._resolve_folder_nodes(session, node_id, key_b64)
        selectable = [
            SelectableFile(
                index=idx,
                id=entry["handle"],
                name=entry["name"],
                path=entry["rel_path"],
                size_bytes=entry["size"],
                selected=True,
            )
            for idx, entry in enumerate(folder_files, start=1)
        ]
        return FileSelector.apply_selection(selectable, options)

    async def _download_and_decrypt_stream(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
        download_url: str,
        aes_key: bytes,
        base_iv: bytes,
        dest_path: Path,
        file_size: int,
        base_downloaded_offset: int,
        on_progress: ProgressCallback,
    ) -> None:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = dest_path.with_name(f"{dest_path.name}.part")
        existing = part_path.stat().st_size if part_path.exists() else 0
        if existing > file_size:
            existing = 0

        block_index = existing // 16
        skip_bytes = existing % 16
        ctr_iv = advance_ctr_iv(base_iv, block_index)
        decryptor = Cipher(algorithms.AES(aes_key), modes.CTR(ctr_iv)).decryptor()

        headers: dict[str, str] = {}
        mode = "wb"
        if existing > 0 and existing < file_size:
            headers["Range"] = f"bytes={existing}-"
            mode = "ab"
            # Prime decryptor keystream past the intra-block offset
            if skip_bytes:
                decryptor.update(b"\x00" * skip_bytes)
        elif existing == file_size and file_size > 0:
            part_path.replace(dest_path)
            return

        last_emit = time.monotonic()
        last_bytes = existing
        ema_speed = 0.0

        async with session.get(download_url, headers=headers) as resp:
            resp.raise_for_status()
            if resp.status == 200 and mode == "ab":
                # Server did not honour Range; restart cleanly
                existing = 0
                mode = "wb"
                decryptor = Cipher(algorithms.AES(aes_key), modes.CTR(base_iv)).decryptor()

            async with aiofiles.open(part_path, mode) as fp:
                async for chunk in resp.content.iter_chunked(self.chunk_size):
                    if task.task_id in self._cancelled_tasks:
                        raise DownloadCancelledError("Mega download cancelled")
                    if task.task_id in self._paused_tasks:
                        raise DownloadPausedError("Mega download paused")

                    plain = decryptor.update(chunk)
                    await fp.write(plain)
                    existing += len(plain)
                    task.downloaded_bytes = base_downloaded_offset + existing

                    now = time.monotonic()
                    dt = now - last_emit
                    if dt >= 0.25:
                        inst = max(0.0, (existing - last_bytes) / dt)
                        ema_speed = inst if ema_speed == 0.0 else (0.35 * inst + 0.65 * ema_speed)
                        task.speed_bps = ema_speed
                        if task.total_bytes and ema_speed > 0:
                            task.eta_seconds = max(0, task.total_bytes - task.downloaded_bytes) / ema_speed
                        last_emit = now
                        last_bytes = existing
                        task.touch()
                        await on_progress(task)

                tail = decryptor.finalize()
                if tail:
                    await fp.write(tail)

        part_path.replace(dest_path)

    async def download(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
        on_progress: ProgressCallback,
    ) -> Path:
        self._paused_tasks.discard(task.task_id)
        self._cancelled_tasks.discard(task.task_id)

        task.status = DownloadStatus.RESOLVING
        task.touch()
        await on_progress(task)

        kind, node_id, key_b64 = self.parse_url(task.url)
        out_dir = Path(task.options.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        if kind == "file":
            aes_key, base_iv = unpack_file_key(key_b64)
            res = await self._api_call(session, [{"a": "g", "g": 1, "p": node_id}])
            info = res[0]
            attrs = decrypt_attr(info["at"], aes_key)
            filename = task.options.filename or attrs.get("n", f"{node_id}.bin")
            file_size = int(info.get("s", 0) or 0)
            dl_url = info["g"]

            task.name = filename
            task.total_bytes = file_size
            dest_path = out_dir / filename
            task.output_path = str(dest_path)
            if not task.files:
                task.files = [
                    SelectableFile(
                        index=1,
                        id=node_id,
                        name=filename,
                        path=filename,
                        size_bytes=file_size,
                        selected=True,
                    )
                ]
            if task.options.pause_for_selection and not task.metadata.get("selection_confirmed"):
                task.status = DownloadStatus.WAITING_SELECTION
                task.touch()
                await on_progress(task)
                raise WaitingSelectionError("Waiting for Mega file selection")

            task.status = DownloadStatus.DOWNLOADING
            task.connections = 1
            task.touch()
            await on_progress(task)

            await self._download_and_decrypt_stream(
                task, session, dl_url, aes_key, base_iv, dest_path, file_size, 0, on_progress
            )
            task.downloaded_bytes = file_size
            task.speed_bps = 0.0
            task.eta_seconds = 0.0
            task.connections = 0
            task.touch()
            await on_progress(task)
            return dest_path

        folder_files = await self._resolve_folder_nodes(session, node_id, key_b64)
        if not task.files:
            task.files = [
                SelectableFile(
                    index=idx,
                    id=entry["handle"],
                    name=entry["name"],
                    path=entry["rel_path"],
                    size_bytes=entry["size"],
                    selected=True,
                )
                for idx, entry in enumerate(folder_files, start=1)
            ]
            FileSelector.apply_selection(task.files, task.options)

        if task.options.pause_for_selection and not task.metadata.get("selection_confirmed"):
            task.status = DownloadStatus.WAITING_SELECTION
            task.touch()
            await on_progress(task)
            raise WaitingSelectionError("Waiting for Mega folder selection")

        selected_ids = {f.id for f in task.files if f.selected}
        selected_entries = [e for e in folder_files if e["handle"] in selected_ids]
        if not selected_entries:
            raise ValueError("No files selected in Mega folder.")

        task.name = task.name or f"mega_folder_{node_id}"
        task.output_path = str(out_dir)
        task.total_bytes = sum(e["size"] for e in selected_entries)
        task.status = DownloadStatus.DOWNLOADING
        task.connections = 1
        task.touch()
        await on_progress(task)

        completed_offset = 0
        for entry in selected_entries:
            if task.task_id in self._cancelled_tasks:
                raise DownloadCancelledError("Mega folder download cancelled")
            if task.task_id in self._paused_tasks:
                raise DownloadPausedError("Mega folder download paused")

            g_res = await self._api_call(
                session,
                [{"a": "g", "g": 1, "n": entry["handle"]}],
                folder_id=node_id,
            )
            dl_url = g_res[0]["g"]
            dest = out_dir / entry["rel_path"]
            await self._download_and_decrypt_stream(
                task,
                session,
                dl_url,
                entry["aes_key"],
                entry["ctr_iv"],
                dest,
                entry["size"],
                completed_offset,
                on_progress,
            )
            completed_offset += entry["size"]
            task.downloaded_bytes = completed_offset

        task.speed_bps = 0.0
        task.eta_seconds = 0.0
        task.connections = 0
        task.touch()
        await on_progress(task)
        return out_dir

    async def pause(self, task: DownloadTask) -> None:
        self._paused_tasks.add(task.task_id)

    async def resume(self, task: DownloadTask) -> None:
        self._paused_tasks.discard(task.task_id)

    async def cancel(self, task: DownloadTask) -> None:
        self._cancelled_tasks.add(task.task_id)
