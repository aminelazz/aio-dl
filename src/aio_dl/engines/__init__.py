"""Download engines exported by aio-dl."""

from aio_dl.engines.base import (
    BaseEngine,
    BaseResolverEngine,
    DownloadCancelledError,
    DownloadPausedError,
    WaitingSelectionError,
)
from aio_dl.engines.buzzheavier import BuzzheavierEngine
from aio_dl.engines.cloud_dev import CloudDevEngine
from aio_dl.engines.filehosts import FileHostEngine
from aio_dl.engines.gdrive import GDriveEngine
from aio_dl.engines.gofile import GofileEngine
from aio_dl.engines.http import HttpEngine
from aio_dl.engines.mediafire import MediafireEngine
from aio_dl.engines.mega import MegaEngine
from aio_dl.engines.pixeldrain import PixeldrainEngine
from aio_dl.engines.torrent import TorrentEngine
from aio_dl.engines.ytdlp import YtDlpEngine

__all__ = [
    "BaseEngine",
    "BaseResolverEngine",
    "BuzzheavierEngine",
    "CloudDevEngine",
    "DownloadCancelledError",
    "DownloadPausedError",
    "FileHostEngine",
    "GDriveEngine",
    "GofileEngine",
    "HttpEngine",
    "MediafireEngine",
    "MegaEngine",
    "PixeldrainEngine",
    "TorrentEngine",
    "WaitingSelectionError",
    "YtDlpEngine",
]
