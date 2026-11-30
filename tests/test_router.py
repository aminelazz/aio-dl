"""Tests for EngineRouter URL and target classification across all 11 engines."""

import pytest

from aio_dl.models import SourceType
from aio_dl.router import EngineRouter


@pytest.mark.parametrize(
    "target,expected",
    [
        ("https://example.com/archive.zip", SourceType.HTTP),
        ("http://localhost:8080/file.bin", SourceType.HTTP),
        ("magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", SourceType.TORRENT),
        ("/tmp/ubuntu.torrent", SourceType.TORRENT),
        ("https://example.org/linux.torrent", SourceType.TORRENT),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", SourceType.YOUTUBE),
        ("https://youtu.be/dQw4w9WgXcQ", SourceType.YOUTUBE),
        ("https://drive.google.com/file/d/1AbCdEfGhIjKlMnOp/view", SourceType.GDRIVE),
        ("https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOp", SourceType.GDRIVE),
        ("https://mega.nz/file/abc123#keyXYZ", SourceType.MEGA),
        ("https://mega.nz/folder/abc123#keyXYZ", SourceType.MEGA),
        ("https://gofile.io/d/XyZ123", SourceType.GOFILE),
        ("https://buzzheavier.com/f/abc123", SourceType.BUZZHEAVIER),
        ("https://bzzhr.co/abc123", SourceType.BUZZHEAVIER),
        ("https://fuckingfast.co/abc123", SourceType.BUZZHEAVIER),
        ("https://pixeldrain.com/u/abc123", SourceType.PIXELDRAIN),
        ("https://pixeldrain.com/l/list123", SourceType.PIXELDRAIN),
        ("https://www.mediafire.com/file/abc123/test.zip/file", SourceType.MEDIAFIRE),
        ("https://www.mediafire.com/folder/key123/myfolder", SourceType.MEDIAFIRE),
        ("https://1fichier.com/?abcdef1234", SourceType.FILEHOST),
        ("https://krakenfiles.com/view/abc123/file.html", SourceType.FILEHOST),
        ("https://www.dropbox.com/s/abc123/file.zip?dl=0", SourceType.CLOUD_DEV),
        ("https://1drv.ms/u/s!abc123", SourceType.CLOUD_DEV),
        ("https://github.com/owner/repo/blob/main/README.md", SourceType.CLOUD_DEV),
        ("https://github.com/owner/repo/releases/latest", SourceType.CLOUD_DEV),
        ("https://huggingface.co/org/model/blob/main/config.json", SourceType.CLOUD_DEV),
    ],
)
def test_router_classification(target: str, expected: SourceType):
    router = EngineRouter()
    engine = router.resolve_engine(target)
    assert engine.source_type == expected


def test_router_override():
    router = EngineRouter()
    engine = router.resolve_engine("https://example.com/custom", override=SourceType.YOUTUBE)
    assert engine.source_type == SourceType.YOUTUBE
