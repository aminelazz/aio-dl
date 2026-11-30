"""Tests for pure-Python bencode parser, multi-file .torrent selection, and TorrentEngine."""

from pathlib import Path

import aiohttp
import pytest

from aio_dl.engines.bencode import bdecode, bencode, parse_torrent_bytes
from aio_dl.engines.torrent import TorrentEngine
from aio_dl.models import DownloadOptions
from aio_dl.selector import FileSelector


def _make_sample_multifile_torrent() -> bytes:
    torrent_dict = {
        b"announce": b"udp://tracker.opentrackr.org:1337/announce",
        b"info": {
            b"name": b"MyRelease",
            b"piece length": 262144,
            b"pieces": b"\x00" * 20,
            b"files": [
                {b"length": 1000, b"path": [b"video.mkv"]},
                {b"length": 50, b"path": [b"readme.txt"]},
                {b"length": 200, b"path": [b"Subs", b"english.srt"]},
            ],
        },
    }
    return bencode(torrent_dict)


def test_bencode_roundtrip_and_torrent_meta():
    raw = _make_sample_multifile_torrent()
    decoded = bdecode(raw)
    assert decoded[b"info"][b"name"] == b"MyRelease"

    meta = parse_torrent_bytes(raw)
    assert meta.name == "MyRelease"
    assert meta.total_size == 1250
    assert len(meta.info_hash) == 40
    assert len(meta.files) == 3
    assert [f.path for f in meta.files] == ["video.mkv", "readme.txt", "Subs/english.srt"]
    assert meta.to_magnet_uri().startswith(f"magnet:?xt=urn:btih:{meta.info_hash}")


@pytest.mark.asyncio
async def test_torrent_inspect_with_selection(tmp_path: Path):
    torrent_path = tmp_path / "sample.torrent"
    torrent_path.write_bytes(_make_sample_multifile_torrent())

    engine = TorrentEngine()
    opts = DownloadOptions(include_pattern="*.mkv,*.srt", exclude_pattern="*.txt")
    async with aiohttp.ClientSession() as session:
        files = await engine.inspect(str(torrent_path), session, opts)

    assert [f.selected for f in files] == [True, False, True]
    assert FileSelector.selected_indices_string(files) == "1,3"
