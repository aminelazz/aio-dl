"""Core data models and enums for aio-dl (Python 3.10+ compatible)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class DownloadStatus(str, Enum):
    """Lifecycle status of a download task."""

    QUEUED = "queued"
    RESOLVING = "resolving"
    WAITING_SELECTION = "waiting_selection"
    DOWNLOADING = "downloading"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SEEDING = "seeding"


class SourceType(str, Enum):
    """Supported download engine identifiers."""

    HTTP = "http"
    TORRENT = "torrent"
    YOUTUBE = "youtube"
    GDRIVE = "gdrive"
    MEGA = "mega"
    GOFILE = "gofile"
    BUZZHEAVIER = "buzzheavier"
    PIXELDRAIN = "pixeldrain"
    MEDIAFIRE = "mediafire"
    FILEHOST = "filehost"
    CLOUD_DEV = "cloud_dev"


class SelectableFile(BaseModel):
    """Represents an individual file/item inside a multi-file container."""

    index: int
    id: str
    name: str
    path: str
    size_bytes: Optional[int] = None
    selected: bool = True


class ResolvedItem(BaseModel):
    """Direct HTTP download target produced by a resolver engine."""

    index: int = 1
    url: str
    filename: Optional[str] = None
    subfolder: str = ""
    total_bytes: Optional[int] = None
    headers: dict[str, str] = Field(default_factory=dict)
    cookies: dict[str, str] = Field(default_factory=dict)
    max_connections: Optional[int] = None


class SegmentInfo(BaseModel):
    """Byte-range segment tracking state for resumable HTTP downloads."""

    index: int
    start_byte: int
    end_byte: int
    downloaded_bytes: int = 0
    completed: bool = False


class DownloadOptions(BaseModel):
    """User-configurable options for a download task."""

    output_dir: str = "./downloads"
    filename: Optional[str] = None
    connections: int = Field(default=8, ge=1, le=64)
    max_retries: int = Field(default=5, ge=0, le=50)
    password: Optional[str] = None
    select_files: Optional[str] = None
    include_pattern: Optional[str] = None
    exclude_pattern: Optional[str] = None
    pause_for_selection: bool = False
    headers: dict[str, str] = Field(default_factory=dict)
    cookies: dict[str, str] = Field(default_factory=dict)
    format_selector: str = "bestvideo+bestaudio/best"
    engine_override: Optional[SourceType] = None
    seed_time: int = Field(default=0, ge=0)
    speed_limit_bps: Optional[int] = Field(default=None, ge=1)


class DownloadTask(BaseModel):
    """Runtime and persisted state for a download task."""

    task_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    url: str
    name: str = ""
    source_type: SourceType = SourceType.HTTP
    status: DownloadStatus = DownloadStatus.QUEUED
    output_path: Optional[str] = None
    total_bytes: Optional[int] = None
    downloaded_bytes: int = 0
    speed_bps: float = 0.0
    eta_seconds: Optional[float] = None
    connections: int = 0
    peers: int = 0
    seeders: int = 0
    files: list[SelectableFile] = Field(default_factory=list)
    segments: list[SegmentInfo] = Field(default_factory=list)
    error: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    options: DownloadOptions = Field(default_factory=DownloadOptions)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    @property
    def progress_pct(self) -> float:
        """Return completion percentage in [0.0, 100.0]."""
        if self.total_bytes and self.total_bytes > 0:
            return min(100.0, (self.downloaded_bytes / self.total_bytes) * 100.0)
        if self.status == DownloadStatus.COMPLETED:
            return 100.0
        return 0.0

    def touch(self) -> None:
        """Update the modification timestamp."""
        self.updated_at = _utcnow()


class GlobalStats(BaseModel):
    """Aggregate download manager statistics."""

    active_count: int = 0
    queued_count: int = 0
    paused_count: int = 0
    waiting_selection_count: int = 0
    completed_count: int = 0
    failed_count: int = 0
    cancelled_count: int = 0
    total_speed_bps: float = 0.0
    total_downloaded_bytes: int = 0
