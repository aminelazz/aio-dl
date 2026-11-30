"""Target URL/path classifier and engine router."""

from __future__ import annotations

from typing import Optional

from aio_dl.engines import (
    BaseEngine,
    BuzzheavierEngine,
    CloudDevEngine,
    FileHostEngine,
    GDriveEngine,
    GofileEngine,
    HttpEngine,
    MediafireEngine,
    MegaEngine,
    PixeldrainEngine,
    TorrentEngine,
    YtDlpEngine,
)
from aio_dl.models import SourceType


class EngineRouter:
    """Routes any URL, magnet link, or local .torrent path to its matching engine."""

    def __init__(self, aria2_bin: Optional[str] = None) -> None:
        self.http_engine = HttpEngine()
        self.torrent_engine = TorrentEngine(aria2_bin=aria2_bin)
        self.ytdlp_engine = YtDlpEngine()
        self.gdrive_engine = GDriveEngine(self.http_engine)
        self.mega_engine = MegaEngine()
        self.gofile_engine = GofileEngine(self.http_engine)
        self.buzzheavier_engine = BuzzheavierEngine(self.http_engine)
        self.pixeldrain_engine = PixeldrainEngine(self.http_engine)
        self.mediafire_engine = MediafireEngine(self.http_engine)
        self.filehost_engine = FileHostEngine(self.http_engine)
        self.cloud_dev_engine = CloudDevEngine(self.http_engine)

        self._engines: list[BaseEngine] = [
            self.torrent_engine,
            self.gdrive_engine,
            self.mega_engine,
            self.gofile_engine,
            self.buzzheavier_engine,
            self.pixeldrain_engine,
            self.mediafire_engine,
            self.filehost_engine,
            self.cloud_dev_engine,
            self.ytdlp_engine,
            self.http_engine,
        ]
        self._by_source: dict[SourceType, BaseEngine] = {
            engine.source_type: engine for engine in self._engines
        }

    def get_engine_by_source(self, source_type: SourceType) -> BaseEngine:
        """Return the engine registered for a specific SourceType."""
        return self._by_source[source_type]

    def resolve_engine(
        self,
        target: str,
        override: Optional[SourceType] = None,
    ) -> BaseEngine:
        """Select the appropriate engine for a target URL or path."""
        if override is not None:
            return self._by_source[override]

        for engine in self._engines:
            if engine.can_handle(target):
                return engine

        raise ValueError(f"No download engine available for target: {target}")

    async def close(self) -> None:
        """Shut down all engine resources (including managed aria2c)."""
        for engine in self._engines:
            await engine.close()
