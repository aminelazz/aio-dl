"""BitTorrent engine backed by a managed aria2c JSON-RPC subprocess + bencode parser."""

from __future__ import annotations

import asyncio
import base64
import secrets
import shutil
import socket
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlparse

import aiohttp

from aio_dl.engines.base import (
    BaseEngine,
    DownloadCancelledError,
    DownloadPausedError,
    ProgressCallback,
    WaitingSelectionError,
)
from aio_dl.engines.bencode import parse_torrent_bytes
from aio_dl.models import (
    DownloadOptions,
    DownloadStatus,
    DownloadTask,
    SelectableFile,
    SourceType,
)
from aio_dl.selector import FileSelector


class Aria2RpcClient:
    """Lightweight async JSON-RPC client for a managed aria2c daemon."""

    def __init__(self, endpoint: str, secret: str) -> None:
        self.endpoint = endpoint
        self.secret = secret
        self._req_id = 0

    async def call(
        self,
        session: aiohttp.ClientSession,
        method: str,
        *params: Any,
    ) -> Any:
        self._req_id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": str(self._req_id),
            "method": method,
            "params": [f"token:{self.secret}", *params],
        }
        async with session.post(self.endpoint, json=payload) as resp:
            data = await resp.json()
        if "error" in data and data["error"]:
            raise RuntimeError(f"aria2 RPC error ({method}): {data['error']}")
        return data.get("result")


class TorrentEngine(BaseEngine):
    """BitTorrent engine supporting magnet links and .torrent files with per-file selection."""

    source_type = SourceType.TORRENT

    def __init__(self, aria2_bin: Optional[str] = None, poll_interval: float = 0.5) -> None:
        self.aria2_bin = aria2_bin or shutil.which("aria2c") or "aria2c"
        self.poll_interval = poll_interval
        self._process: Optional[asyncio.subprocess.Process] = None
        self._rpc: Optional[Aria2RpcClient] = None
        self._startup_lock = asyncio.Lock()
        self._paused_tasks: set[str] = set()
        self._cancelled_tasks: set[str] = set()

    @classmethod
    def can_handle(cls, target: str) -> bool:
        lower = target.strip().lower()
        if lower.startswith("magnet:?"):
            return True
        parsed_path = urlparse(lower).path
        if lower.endswith(".torrent") or parsed_path.endswith(".torrent"):
            return True
        return Path(target).suffix.lower() == ".torrent"

    @staticmethod
    def _find_free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    async def _ensure_daemon(self, session: aiohttp.ClientSession) -> Aria2RpcClient:
        async with self._startup_lock:
            if self._process is not None and self._process.returncode is None and self._rpc is not None:
                return self._rpc

            if not shutil.which(self.aria2_bin) and not Path(self.aria2_bin).exists():
                raise RuntimeError(
                    "aria2c executable was not found in PATH. Install aria2 to download torrents."
                )

            port = self._find_free_port()
            secret = secrets.token_hex(16)
            cmd = [
                self.aria2_bin,
                "--enable-rpc=true",
                "--rpc-listen-all=false",
                f"--rpc-listen-port={port}",
                f"--rpc-secret={secret}",
                "--quiet=true",
                "--enable-dht=true",
                "--bt-enable-lpd=true",
                "--enable-peer-exchange=true",
                "--follow-torrent=mem",
                "--seed-time=0",
            ]
            self._process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self._rpc = Aria2RpcClient(f"http://127.0.0.1:{port}/jsonrpc", secret)

            for _ in range(30):
                try:
                    await self._rpc.call(session, "aria2.getVersion")
                    return self._rpc
                except Exception:
                    await asyncio.sleep(0.1)

            raise RuntimeError("Failed to start managed aria2c RPC daemon")

    async def _load_torrent_bytes(
        self,
        target: str,
        session: aiohttp.ClientSession,
    ) -> Optional[bytes]:
        if target.lower().startswith("magnet:?"):
            return None
        if target.lower().startswith(("http://", "https://")):
            async with session.get(target) as resp:
                resp.raise_for_status()
                return await resp.read()
        local_path = Path(target)
        if local_path.exists():
            return await asyncio.to_thread(local_path.read_bytes)
        raise FileNotFoundError(f"Torrent file not found: {target}")

    @staticmethod
    def _aria_files_to_selectable(
        aria_files: list[dict[str, Any]],
        base_dir: Optional[Path] = None,
    ) -> list[SelectableFile]:
        result: list[SelectableFile] = []
        for idx, entry in enumerate(aria_files, start=1):
            raw_path = entry.get("path", f"file_{idx}")
            rel_path = raw_path
            if base_dir is not None:
                try:
                    rel_path = str(Path(raw_path).relative_to(base_dir)).replace("\\", "/")
                except Exception:
                    rel_path = Path(raw_path).name
            name = Path(rel_path).name or rel_path
            length_str = entry.get("length")
            size = int(length_str) if length_str and str(length_str).isdigit() else None
            selected = str(entry.get("selected", "true")).lower() == "true"
            result.append(
                SelectableFile(
                    index=int(entry.get("index", idx)),
                    id=str(entry.get("index", idx)),
                    name=name,
                    path=rel_path,
                    size_bytes=size,
                    selected=selected,
                )
            )
        return result

    async def inspect(
        self,
        target: str,
        session: aiohttp.ClientSession,
        options: DownloadOptions,
    ) -> list[SelectableFile]:
        torrent_bytes = await self._load_torrent_bytes(target, session)
        if torrent_bytes is not None:
            meta = parse_torrent_bytes(torrent_bytes)
            return FileSelector.apply_selection(meta.files, options)

        # Magnet link: try resolving metadata via aria2c briefly if available, else parse dn
        try:
            rpc = await self._ensure_daemon(session)
            tmp_dir = Path(options.output_dir)
            tmp_dir.mkdir(parents=True, exist_ok=True)
            gid = await rpc.call(
                session,
                "aria2.addUri",
                [target],
                {"dir": str(tmp_dir), "bt-metadata-only": "true", "bt-save-metadata": "false"},
            )
            try:
                for _ in range(40):
                    status = await rpc.call(session, "aria2.tellStatus", gid)
                    followed = status.get("followedBy") or []
                    if followed:
                        gid = followed[0]
                    files = await rpc.call(session, "aria2.getFiles", gid)
                    if files and not any(
                        str(f.get("path", "")).startswith("[METADATA]") for f in files
                    ):
                        selectable = self._aria_files_to_selectable(files, base_dir=tmp_dir)
                        return FileSelector.apply_selection(selectable, options)
                    if status.get("status") == "complete":
                        break
                    await asyncio.sleep(0.5)
            finally:
                try:
                    await rpc.call(session, "aria2.forceRemove", gid)
                except Exception:
                    pass
        except Exception:
            pass

        qs = parse_qs(urlparse(target).query)
        dn = unquote(qs.get("dn", ["magnet-torrent"])[0])
        return FileSelector.apply_selection(
            [SelectableFile(index=1, id="1", name=dn, path=dn, selected=True)],
            options,
        )

    async def download(
        self,
        task: DownloadTask,
        session: aiohttp.ClientSession,
        on_progress: ProgressCallback,
    ) -> Path:
        self._paused_tasks.discard(task.task_id)
        self._cancelled_tasks.discard(task.task_id)

        rpc = await self._ensure_daemon(session)
        out_dir = Path(task.options.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        task.status = DownloadStatus.RESOLVING
        task.output_path = str(out_dir)
        task.touch()
        await on_progress(task)

        torrent_bytes = await self._load_torrent_bytes(task.url, session)
        aria_opts: dict[str, str] = {
            "dir": str(out_dir),
            "seed-time": str(task.options.seed_time),
        }
        if task.options.speed_limit_bps:
            aria_opts["max-download-limit"] = str(task.options.speed_limit_bps)

        existing_gid = task.metadata.get("aria2_gid")
        if existing_gid and task.metadata.get("selection_confirmed"):
            gid = existing_gid
            if task.files:
                sel_str = FileSelector.selected_indices_string(task.files)
                if sel_str:
                    await rpc.call(session, "aria2.changeOption", gid, {"select-file": sel_str})
            await rpc.call(session, "aria2.unpause", gid)
        elif torrent_bytes is not None:
            meta = parse_torrent_bytes(torrent_bytes)
            task.name = task.options.filename or meta.name
            task.total_bytes = meta.total_size
            task.metadata["info_hash"] = meta.info_hash

            if not task.files:
                task.files = meta.files
                FileSelector.apply_selection(task.files, task.options)

            if task.options.pause_for_selection and not task.metadata.get("selection_confirmed"):
                task.status = DownloadStatus.WAITING_SELECTION
                task.touch()
                await on_progress(task)
                raise WaitingSelectionError("Waiting for torrent file selection")

            sel_str = FileSelector.selected_indices_string(task.files)
            if sel_str:
                aria_opts["select-file"] = sel_str

            b64_torrent = base64.b64encode(torrent_bytes).decode("ascii")
            gid = await rpc.call(session, "aria2.addTorrent", b64_torrent, [], aria_opts)
        else:
            qs = parse_qs(urlparse(task.url).query)
            task.name = task.options.filename or unquote(qs.get("dn", ["magnet-download"])[0])
            gid = await rpc.call(session, "aria2.addUri", [task.url], aria_opts)

        task.metadata["aria2_gid"] = gid
        selection_applied = torrent_bytes is not None

        while True:
            if task.task_id in self._cancelled_tasks:
                try:
                    await rpc.call(session, "aria2.forceRemove", gid)
                except Exception:
                    pass
                raise DownloadCancelledError("Torrent download cancelled")

            if task.task_id in self._paused_tasks:
                try:
                    await rpc.call(session, "aria2.pause", gid)
                except Exception:
                    pass
                raise DownloadPausedError("Torrent download paused")

            status = await rpc.call(session, "aria2.tellStatus", gid)
            followed = status.get("followedBy") or []
            if followed:
                gid = followed[0]
                task.metadata["aria2_gid"] = gid
                status = await rpc.call(session, "aria2.tellStatus", gid)

            aria_state = status.get("status", "")
            bt_info = status.get("bittorrent", {})
            bt_name = bt_info.get("info", {}).get("name")
            if bt_name:
                task.name = bt_name

            aria_files = status.get("files") or []
            is_real_files = bool(aria_files) and not any(
                str(f.get("path", "")).startswith("[METADATA]") for f in aria_files
            )
            if is_real_files and not selection_applied:
                if not task.files:
                    task.files = self._aria_files_to_selectable(aria_files, base_dir=out_dir)
                    FileSelector.apply_selection(task.files, task.options)

                if task.options.pause_for_selection and not task.metadata.get("selection_confirmed"):
                    await rpc.call(session, "aria2.pause", gid)
                    task.status = DownloadStatus.WAITING_SELECTION
                    task.touch()
                    await on_progress(task)
                    raise WaitingSelectionError("Waiting for magnet file selection")

                sel_str = FileSelector.selected_indices_string(task.files)
                if sel_str and (
                    task.options.select_files
                    or task.options.include_pattern
                    or task.options.exclude_pattern
                    or task.metadata.get("selection_confirmed")
                ):
                    await rpc.call(session, "aria2.changeOption", gid, {"select-file": sel_str})
                selection_applied = True

            total_len = int(status.get("totalLength", 0) or 0)
            completed_len = int(status.get("completedLength", 0) or 0)
            dl_speed = float(status.get("downloadSpeed", 0) or 0)
            task.total_bytes = total_len if total_len > 0 else task.total_bytes
            task.downloaded_bytes = completed_len
            task.speed_bps = dl_speed
            task.connections = int(status.get("connections", 0) or 0)
            task.seeders = int(status.get("numSeeders", 0) or 0)
            task.peers = task.connections
            if task.total_bytes and dl_speed > 0:
                task.eta_seconds = max(0, task.total_bytes - completed_len) / dl_speed

            if aria_state == "complete":
                task.speed_bps = 0.0
                task.eta_seconds = 0.0
                task.touch()
                await on_progress(task)
                return out_dir / task.name if (out_dir / task.name).exists() else out_dir

            if aria_state == "error":
                err_msg = status.get("errorMessage") or f"aria2 error code {status.get('errorCode')}"
                raise RuntimeError(err_msg)

            task.status = (
                DownloadStatus.SEEDING
                if status.get("seeder") == "true"
                else DownloadStatus.DOWNLOADING
            )
            task.touch()
            await on_progress(task)
            await asyncio.sleep(self.poll_interval)

    async def pause(self, task: DownloadTask) -> None:
        self._paused_tasks.add(task.task_id)
        gid = task.metadata.get("aria2_gid")
        if gid and self._rpc is not None:
            async with aiohttp.ClientSession() as tmp_sess:
                try:
                    await self._rpc.call(tmp_sess, "aria2.pause", gid)
                except Exception:
                    pass

    async def resume(self, task: DownloadTask) -> None:
        self._paused_tasks.discard(task.task_id)

    async def cancel(self, task: DownloadTask) -> None:
        self._cancelled_tasks.add(task.task_id)
        gid = task.metadata.get("aria2_gid")
        if gid and self._rpc is not None:
            async with aiohttp.ClientSession() as tmp_sess:
                try:
                    await self._rpc.call(tmp_sess, "aria2.forceRemove", gid)
                except Exception:
                    pass

    async def close(self) -> None:
        if self._process is not None and self._process.returncode is None:
            if self._rpc is not None:
                try:
                    async with aiohttp.ClientSession() as sess:
                        await self._rpc.call(sess, "aria2.shutdown")
                except Exception:
                    pass
            try:
                await asyncio.wait_for(self._process.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                self._process.terminate()
                try:
                    await asyncio.wait_for(self._process.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    self._process.kill()
        self._process = None
        self._rpc = None
