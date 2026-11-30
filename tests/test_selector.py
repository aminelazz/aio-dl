"""Tests for FileSelector index ranges and glob pattern filtering."""

import pytest

from aio_dl.models import DownloadOptions, SelectableFile
from aio_dl.selector import FileSelector


def test_parse_and_format_indices():
    parsed = FileSelector.parse_indices("1, 3, 5-8, 7", max_index=10)
    assert parsed == {1, 3, 5, 6, 7, 8}
    assert FileSelector.format_indices(parsed) == "1,3,5-8"


def test_parse_indices_reversed_range():
    parsed = FileSelector.parse_indices("8-5", max_index=10)
    assert parsed == {5, 6, 7, 8}


def test_parse_indices_invalid():
    with pytest.raises(ValueError):
        FileSelector.parse_indices("1,2-")


def test_glob_include_exclude_and_combined_selection():
    files = [
        SelectableFile(index=1, id="1", name="movie.mkv", path="Season1/movie.mkv"),
        SelectableFile(index=2, id="2", name="sample.mkv", path="Season1/sample.mkv"),
        SelectableFile(index=3, id="3", name="readme.txt", path="readme.txt"),
        SelectableFile(index=4, id="4", name="subs.srt", path="Subs/subs.srt"),
        SelectableFile(index=5, id="5", name="trailer.mp4", path="trailer.mp4"),
    ]
    opts = DownloadOptions(
        select_files="1-4",
        include_pattern="*.mkv,*.srt",
        exclude_pattern="*sample*",
    )
    FileSelector.apply_selection(files, opts)
    selected_ids = [f.index for f in files if f.selected]
    assert selected_ids == [1, 4]
    assert FileSelector.selected_indices_string(files) == "1,4"
