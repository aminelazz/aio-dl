"""Tests for YtDlpEngine playlist inspection, selection, and cooperative cancellation."""

from pathlib import Path
from unittest.mock import patch

import aiohttp
import pytest

from aio_dl.engines.base import DownloadCancelledError
from aio_dl.engines.ytdlp import YtDlpEngine
from aio_dl.models import DownloadOptions, DownloadTask


@pytest.mark.asyncio
async def test_ytdlp_inspect_playlist_and_selection():
    fake_info = {
        "title": "Course Playlist",
        "entries": [
            {"id": "v1", "title": "Lecture 1 - Intro", "ext": "mp4", "filesize": 1000},
            {"id": "v2", "title": "Lecture 2 - Setup", "ext": "mp4", "filesize": 2000},
            {"id": "v3", "title": "Bonus Notes", "ext": "mp4", "filesize": 500},
        ],
    }

    engine = YtDlpEngine()
    opts = DownloadOptions(select_files="1,3")
    with patch.object(YtDlpEngine, "_extract_info_sync", return_value=fake_info):
        async with aiohttp.ClientSession() as session:
            files = await engine.inspect("https://www.youtube.com/playlist?list=PL123", session, opts)

    assert len(files) == 3
    assert [f.selected for f in files] == [True, False, True]
    assert files[0].name == "Lecture 1 - Intro.mp4"


@pytest.mark.asyncio
async def test_ytdlp_cooperative_cancel(tmp_path: Path):
    engine = YtDlpEngine()
    task = DownloadTask(
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        options=DownloadOptions(output_dir=str(tmp_path)),
    )

    class FakeYDL:
        def __init__(self, opts):
            self.hooks = opts["progress_hooks"]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=True):
            engine._cancelled_tasks.add(task.task_id)
            self.hooks[0]({"status": "downloading", "downloaded_bytes": 100, "total_bytes": 1000})
            return {}

        def prepare_filename(self, info):
            return str(tmp_path / "video.mp4")

    async def _noop(t: DownloadTask) -> None:
        return None

    with patch("aio_dl.engines.ytdlp.yt_dlp.YoutubeDL", FakeYDL):
        async with aiohttp.ClientSession() as session:
            with pytest.raises(DownloadCancelledError):
                await engine.download(task, session, _noop)
