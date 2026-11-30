"""Pure-Python Bencode encoder/decoder and .torrent metadata parser."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aio_dl.models import SelectableFile


class BencodeError(ValueError):
    """Raised when malformed bencoded data is encountered."""


def _decode_at(data: bytes, idx: int) -> tuple[Any, int]:
    if idx >= len(data):
        raise BencodeError("Unexpected end of bencoded data")

    token = data[idx : idx + 1]
    if token == b"i":
        end = data.find(b"e", idx + 1)
        if end == -1:
            raise BencodeError("Unterminated bencode integer")
        return int(data[idx + 1 : end]), end + 1

    if token == b"l":
        items: list[Any] = []
        pos = idx + 1
        while pos < len(data) and data[pos : pos + 1] != b"e":
            val, pos = _decode_at(data, pos)
            items.append(val)
        if pos >= len(data):
            raise BencodeError("Unterminated bencode list")
        return items, pos + 1

    if token == b"d":
        mapping: dict[bytes, Any] = {}
        pos = idx + 1
        while pos < len(data) and data[pos : pos + 1] != b"e":
            key, pos = _decode_at(data, pos)
            if not isinstance(key, bytes):
                raise BencodeError("Bencode dict keys must be bytes")
            val, pos = _decode_at(data, pos)
            mapping[key] = val
        if pos >= len(data):
            raise BencodeError("Unterminated bencode dict")
        return mapping, pos + 1

    if token.isdigit():
        colon = data.find(b":", idx)
        if colon == -1:
            raise BencodeError("Missing ':' in bencode byte string")
        length = int(data[idx:colon])
        start = colon + 1
        end = start + length
        if end > len(data):
            raise BencodeError("Bencode byte string exceeds input length")
        return data[start:end], end

    raise BencodeError(f"Invalid bencode token {token!r} at offset {idx}")


def bdecode(data: bytes) -> Any:
    """Decode a bencoded byte string into Python primitives."""
    value, next_pos = _decode_at(data, 0)
    if next_pos != len(data):
        raise BencodeError("Trailing bytes after bencoded object")
    return value


def bencode(value: Any) -> bytes:
    """Encode a Python value (int, bytes, str, list, dict) into bencode bytes."""
    if isinstance(value, bool):
        raise TypeError("Bencode does not support bool directly")
    if isinstance(value, int):
        return f"i{value}e".encode("ascii")
    if isinstance(value, bytes):
        return f"{len(value)}:".encode("ascii") + value
    if isinstance(value, str):
        raw = value.encode("utf-8")
        return f"{len(raw)}:".encode("ascii") + raw
    if isinstance(value, list):
        return b"l" + b"".join(bencode(item) for item in value) + b"e"
    if isinstance(value, dict):
        items: list[bytes] = []
        encoded_keys: list[tuple[bytes, Any]] = []
        for k, v in value.items():
            kb = k if isinstance(k, bytes) else str(k).encode("utf-8")
            encoded_keys.append((kb, v))
        encoded_keys.sort(key=lambda pair: pair[0])
        for kb, v in encoded_keys:
            items.append(bencode(kb) + bencode(v))
        return b"d" + b"".join(items) + b"e"
    raise TypeError(f"Unsupported type for bencode: {type(value)!r}")


@dataclass
class TorrentMeta:
    """Parsed metadata from a .torrent file."""

    info_hash: str
    name: str
    total_size: int
    piece_length: int
    trackers: list[str]
    files: list[SelectableFile]

    def to_magnet_uri(self) -> str:
        """Build a magnet URI from this torrent's info_hash, name, and trackers."""
        parts = [f"magnet:?xt=urn:btih:{self.info_hash}"]
        if self.name:
            parts.append(f"dn={quote(self.name)}")
        for tr in self.trackers:
            parts.append(f"tr={quote(tr)}")
        return "&".join(parts)


def parse_torrent_bytes(data: bytes) -> TorrentMeta:
    """Parse raw .torrent bytes into a TorrentMeta descriptor."""
    root = bdecode(data)
    if not isinstance(root, dict) or b"info" not in root:
        raise BencodeError("Missing 'info' dictionary in torrent file")

    info = root[b"info"]
    if not isinstance(info, dict):
        raise BencodeError("'info' entry must be a bencode dictionary")

    info_hash = hashlib.sha1(bencode(info)).hexdigest()
    name_raw = info.get(b"name.utf-8") or info.get(b"name") or b"torrent"
    name = name_raw.decode("utf-8", errors="replace") if isinstance(name_raw, bytes) else str(name_raw)
    piece_length = int(info.get(b"piece length", 0))

    trackers: list[str] = []
    if b"announce" in root and isinstance(root[b"announce"], bytes):
        trackers.append(root[b"announce"].decode("utf-8", errors="replace"))
    if b"announce-list" in root and isinstance(root[b"announce-list"], list):
        for tier in root[b"announce-list"]:
            if isinstance(tier, list):
                for item in tier:
                    if isinstance(item, bytes):
                        url = item.decode("utf-8", errors="replace")
                        if url not in trackers:
                            trackers.append(url)

    files: list[SelectableFile] = []
    if b"files" in info and isinstance(info[b"files"], list):
        total_size = 0
        for idx, entry in enumerate(info[b"files"], start=1):
            length = int(entry[b"length"])
            total_size += length
            path_parts = entry.get(b"path.utf-8") or entry.get(b"path") or []
            parts = [
                p.decode("utf-8", errors="replace") if isinstance(p, bytes) else str(p)
                for p in path_parts
            ]
            rel_path = "/".join(parts) if parts else f"file_{idx}"
            file_name = parts[-1] if parts else rel_path
            files.append(
                SelectableFile(
                    index=idx,
                    id=str(idx),
                    name=file_name,
                    path=rel_path,
                    size_bytes=length,
                    selected=True,
                )
            )
    else:
        total_size = int(info.get(b"length", 0))
        files.append(
            SelectableFile(
                index=1,
                id="1",
                name=name,
                path=name,
                size_bytes=total_size,
                selected=True,
            )
        )

    return TorrentMeta(
        info_hash=info_hash,
        name=name,
        total_size=total_size,
        piece_length=piece_length,
        trackers=trackers,
        files=files,
    )


def parse_torrent_file(path: str | Path) -> TorrentMeta:
    """Read and parse a local .torrent file."""
    return parse_torrent_bytes(Path(path).read_bytes())
