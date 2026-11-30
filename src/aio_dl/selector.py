"""Universal file selection utilities across torrents, folders, lists, and playlists."""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable
from typing import Optional

from aio_dl.models import DownloadOptions, SelectableFile


class FileSelector:
    """Parse index ranges and glob patterns to select files inside multi-file containers."""

    @staticmethod
    def parse_indices(
        spec: str | list[int] | set[int] | None,
        max_index: Optional[int] = None,
    ) -> set[int]:
        """Parse index specifications such as '1,3,5-8' into a set of 1-based integers."""
        if spec is None:
            return set()
        if isinstance(spec, (list, set)):
            result = {int(i) for i in spec if int(i) >= 1}
            if max_index is not None:
                result = {i for i in result if i <= max_index}
            return result

        cleaned = spec.strip()
        if not cleaned or cleaned.lower() == "all":
            if max_index is not None:
                return set(range(1, max_index + 1))
            return set()

        result: set[int] = set()
        for token in cleaned.split(","):
            part = token.strip()
            if not part:
                continue
            if "-" in part:
                bounds = part.split("-", 1)
                start_str, end_str = bounds[0].strip(), bounds[1].strip()
                if not start_str or not end_str:
                    raise ValueError(f"Invalid range token: {part!r}")
                start, end = int(start_str), int(end_str)
                if start > end:
                    start, end = end, start
                for idx in range(max(1, start), end + 1):
                    if max_index is None or idx <= max_index:
                        result.add(idx)
            else:
                idx = int(part)
                if idx >= 1 and (max_index is None or idx <= max_index):
                    result.add(idx)
        return result

    @staticmethod
    def format_indices(indices: Iterable[int]) -> str:
        """Format sorted integer indices into compact range notation (e.g., '1,3,5-8')."""
        sorted_ids = sorted({int(i) for i in indices if int(i) >= 1})
        if not sorted_ids:
            return ""
        ranges: list[str] = []
        start = prev = sorted_ids[0]
        for idx in sorted_ids[1:]:
            if idx == prev + 1:
                prev = idx
            else:
                ranges.append(f"{start}-{prev}" if start != prev else str(start))
                start = prev = idx
        ranges.append(f"{start}-{prev}" if start != prev else str(start))
        return ",".join(ranges)

    @staticmethod
    def _split_patterns(pattern_str: Optional[str]) -> list[str]:
        if not pattern_str:
            return []
        return [p.strip().lower() for p in pattern_str.split(",") if p.strip()]

    @classmethod
    def matches_globs(
        cls,
        path: str,
        name: str,
        include_pattern: Optional[str] = None,
        exclude_pattern: Optional[str] = None,
    ) -> bool:
        """Return True if path/name satisfies include and exclude glob patterns."""
        norm_path = path.replace("\\", "/").lower()
        norm_name = name.lower()

        includes = cls._split_patterns(include_pattern)
        if includes:
            matched = any(
                fnmatch.fnmatch(norm_name, pat) or fnmatch.fnmatch(norm_path, pat)
                for pat in includes
            )
            if not matched:
                return False

        excludes = cls._split_patterns(exclude_pattern)
        if excludes:
            excluded = any(
                fnmatch.fnmatch(norm_name, pat) or fnmatch.fnmatch(norm_path, pat)
                for pat in excludes
            )
            if excluded:
                return False

        return True

    @classmethod
    def apply_selection(
        cls,
        files: list[SelectableFile],
        options: DownloadOptions,
    ) -> list[SelectableFile]:
        """Update `.selected` on every SelectableFile using options."""
        if not files:
            return files

        has_index_spec = options.select_files is not None and options.select_files.strip() != ""
        has_glob_spec = bool(options.include_pattern or options.exclude_pattern)

        if not has_index_spec and not has_glob_spec:
            return files

        max_idx = max(f.index for f in files)
        selected_indices = (
            cls.parse_indices(options.select_files, max_index=max_idx)
            if has_index_spec
            else {f.index for f in files}
        )

        for item in files:
            idx_ok = item.index in selected_indices
            glob_ok = cls.matches_globs(
                item.path,
                item.name,
                include_pattern=options.include_pattern,
                exclude_pattern=options.exclude_pattern,
            )
            item.selected = idx_ok and glob_ok

        return files

    @classmethod
    def selected_indices_string(cls, files: list[SelectableFile]) -> str:
        """Return compact range string for all currently selected files."""
        return cls.format_indices(f.index for f in files if f.selected)
