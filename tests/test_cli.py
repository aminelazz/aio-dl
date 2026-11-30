"""Tests for the Typer + Rich CLI commands."""

from pathlib import Path

from typer.testing import CliRunner

from aio_dl.cli import app
from aio_dl.engines.bencode import bencode

runner = CliRunner()


def test_cli_help_and_inspect_torrent(tmp_path: Path):
    res_help = runner.invoke(app, ["--help"])
    assert res_help.exit_code == 0
    assert "download" in res_help.output
    assert "inspect" in res_help.output
    assert "serve" in res_help.output

    torrent_path = tmp_path / "bundle.torrent"
    torrent_path.write_bytes(
        bencode(
            {
                b"info": {
                    b"name": b"TestBundle",
                    b"piece length": 16384,
                    b"pieces": b"\x00" * 20,
                    b"files": [
                        {b"length": 1024, b"path": [b"ep01.mkv"]},
                        {b"length": 256, b"path": [b"notes.txt"]},
                    ],
                }
            }
        )
    )

    res_inspect = runner.invoke(
        app,
        ["inspect", str(torrent_path), "--include", "*.mkv"],
    )
    assert res_inspect.exit_code == 0
    assert "ep01.mkv" in res_inspect.output
    assert "notes.txt" in res_inspect.output
