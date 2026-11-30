"""Persistent JSON session storage for download tasks."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Optional

from aio_dl.models import DownloadTask


class SessionStore:
    """Reads and writes DownloadTask state atomically to a JSON file."""

    def __init__(self, path: Optional[Path | str] = None) -> None:
        if path is None:
            default_dir = Path.home() / ".aio-dl"
            self.path = default_dir / "session.json"
        else:
            self.path = Path(path)
        self._lock = asyncio.Lock()

    async def save(self, tasks: list[DownloadTask]) -> None:
        """Persist task snapshots to disk using a temporary file swap."""
        async with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            serialized = json.dumps(
                [task.model_dump(mode="json") for task in tasks],
                indent=2,
            )
            tmp_path = self.path.with_suffix(".tmp")
            await asyncio.to_thread(tmp_path.write_text, serialized, "utf-8")
            await asyncio.to_thread(tmp_path.replace, self.path)

    async def load(self) -> list[DownloadTask]:
        """Load persisted tasks from disk if the session file exists."""
        async with self._lock:
            if not self.path.exists():
                return []
            try:
                raw = await asyncio.to_thread(self.path.read_text, "utf-8")
                items = json.loads(raw)
                return [DownloadTask.model_validate(item) for item in items]
            except Exception:
                return []
