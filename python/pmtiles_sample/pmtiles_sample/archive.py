"""Minimal, allocation-conscious PMTiles v3 archive reader.

Only the parts needed to locate a single tile are implemented: the 127-byte
header, gzip-compressed root/leaf directories and the Hilbert-curve tile ID
mapping.  The directory encodings follow the same algorithm as the upstream
PMTiles reference implementations (see python/pmtiles in the specification
repository).
"""

from __future__ import annotations

import gzip
import io
import zlib
from dataclasses import dataclass
from typing import Optional

from .errors import ArchiveError, TileNotFoundError

# Header compression enum (spec 3.3).
_COMPRESSION_NONE = 1
_COMPRESSION_GZIP = 2
_TILE_TYPE_MVT = 1


@dataclass(slots=True)
class Entry:
    tile_id: int
    offset: int
    length: int
    run_length: int


@dataclass(slots=True)
class Header:
    root_offset: int
    root_length: int
    metadata_offset: int
    metadata_length: int
    leaf_offset: int
    leaf_length: int
    tile_data_offset: int
    tile_data_length: int
    internal_compression: int
    tile_compression: int
    tile_type: int
    min_zoom: int
    max_zoom: int


def _rotate(n: int, x: int, y: int, rx: int, ry: int) -> tuple[int, int]:
    if ry == 0:
        if rx != 0:
            x = n - 1 - x
            y = n - 1 - y
        x, y = y, x
    return x, y


def zxy_to_tileid(z: int, x: int, y: int) -> int:
    """Map an XYZ tile (top-left origin) to its PMTiles Hilbert tile ID."""
    if z < 0 or z > 31:
        raise ValueError("tile zoom must be between 0 and 31")
    limit = (1 << z) - 1
    if x < 0 or y < 0 or x > limit or y > limit:
        raise ValueError("tile x/y outside zoom level bounds")
    acc = ((1 << (2 * z)) - 1) // 3
    a = z - 1
    while a >= 0:
        s = 1 << a
        rx = s & x
        ry = s & y
        acc += ((3 * rx) ^ ry) << a
        x, y = _rotate(s, x, y, rx, ry)
        a -= 1
    return acc


def _read_varint(stream: io.BytesIO) -> int:
    result = 0
    shift = 0
    while True:
        raw = stream.read(1)
        if not raw:
            raise ArchiveError("directory entry stream ended inside a varint")
        b = raw[0]
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result
        shift += 7
        if shift > 63:
            raise ArchiveError("directory varint exceeds 64 bits")


def parse_header(blob: bytes) -> Header:
    if len(blob) < 127:
        raise ArchiveError(
            f"archive header truncated: need 127 bytes, got {len(blob)}"
        )
    if blob[:7] != b"PMTiles":
        raise ArchiveError("not a PMTiles archive (magic number missing)")
    if blob[7] != 3:
        raise ArchiveError(
            f"unsupported PMTiles spec version {blob[7]} (only v3 is supported)"
        )

    def u64(pos: int) -> int:
        return int.from_bytes(blob[pos:pos + 8], "little")

    return Header(
        root_offset=u64(8),
        root_length=u64(16),
        metadata_offset=u64(24),
        metadata_length=u64(32),
        leaf_offset=u64(40),
        leaf_length=u64(48),
        tile_data_offset=u64(56),
        tile_data_length=u64(64),
        internal_compression=blob[97],
        tile_compression=blob[98],
        tile_type=blob[99],
        min_zoom=blob[100],
        max_zoom=blob[101],
    )


def parse_directory(blob: bytes, internal_compression: int) -> list[Entry]:
    """Decode one (possibly gzip-compressed) directory into entries."""
    if internal_compression == _COMPRESSION_GZIP:
        try:
            raw = gzip.decompress(blob)
        except (OSError, EOFError, zlib.error) as exc:
            raise ArchiveError(f"directory gzip body invalid: {exc}") from exc
    elif internal_compression == _COMPRESSION_NONE:
        raw = blob
    else:
        raise ArchiveError(
            "directory uses unsupported compression "
            f"{internal_compression} (only none/gzip are supported)"
        )
    stream = io.BytesIO(raw)
    num = _read_varint(stream)
    if num == 0:
        raise ArchiveError("directory contains zero entries")

    entries = [Entry(0, 0, 0, 0) for _ in range(num)]
    last_id = 0
    for entry in entries:
        last_id += _read_varint(stream)
        entry.tile_id = last_id
    for entry in entries:
        entry.run_length = _read_varint(stream)
    for entry in entries:
        entry.length = _read_varint(stream)
    prev: Optional[Entry] = None
    for entry in entries:
        tmp = _read_varint(stream)
        if prev is not None and tmp == 0:
            entry.offset = prev.offset + prev.length
        else:
            entry.offset = tmp - 1
        prev = entry
    extra = stream.read()
    if extra:
        raise ArchiveError(
            f"{len(extra)} trailing byte(s) after directory entries"
        )
    return entries


def find_tile(entries: list[Entry], tile_id: int) -> Optional[Entry]:
    """Binary search matching the PMTiles reference ``find_tile`` semantics."""
    lo = 0
    hi = len(entries) - 1
    while lo <= hi:
        mid = (lo + hi) >> 1
        candidate = entries[mid].tile_id
        if tile_id > candidate:
            lo = mid + 1
        elif tile_id < candidate:
            hi = mid - 1
        else:
            return entries[mid]
    if hi >= 0:
        entry = entries[hi]
        if entry.run_length == 0:
            return entry
        if tile_id - entry.tile_id < entry.run_length:
            return entry
    return None


class PMTilesArchive:
    """Random-access view over an unmodified PMTiles v3 archive."""

    def __init__(self, source, expect_mvt: bool = True):
        self._source = source
        header_blob = source(0, 127)
        if not header_blob or len(header_blob) != 127:
            raise ArchiveError("archive is shorter than the 127-byte header")
        self.header = parse_header(header_blob)
        if self.header.internal_compression not in (
            _COMPRESSION_NONE, _COMPRESSION_GZIP
        ):
            raise ArchiveError(
                "unsupported internal directory compression "
                f"{self.header.internal_compression}"
            )
        if self.header.tile_compression not in (
            _COMPRESSION_NONE, _COMPRESSION_GZIP
        ):
            raise ArchiveError(
                "unsupported tile compression "
                f"{self.header.tile_compression} (only none/gzip are supported)"
            )
        if expect_mvt and self.header.tile_type != _TILE_TYPE_MVT:
            raise ArchiveError(
                f"archive tile type {self.header.tile_type} is not MVT (1)"
            )

    def _read_directory(self, offset: int, length: int) -> list[Entry]:
        blob = self._source(offset, length)
        if not blob or len(blob) != length:
            raise ArchiveError(
                f"directory at offset {offset} length {length} is truncated"
            )
        return parse_directory(blob, self.header.internal_compression)

    def locate(self, z: int, x: int, y: int) -> tuple[int, int, int]:
        """Return ``(file_offset, length, tile_compression)`` for a tile.

        Raises :class:`TileNotFoundError` for coordinates not in the archive.
        Leaf directories are followed (at most the 4 levels the on-disk
        layout allows).
        """
        tile_id = zxy_to_tileid(z, x, y)
        h = self.header
        dir_offset = h.root_offset
        dir_length = h.root_length
        for _depth in range(4):
            entries = self._read_directory(dir_offset, dir_length)
            entry = find_tile(entries, tile_id)
            if entry is None:
                raise TileNotFoundError(z, x, y)
            if entry.run_length == 0:
                dir_offset = h.leaf_offset + entry.offset
                dir_length = entry.length
                continue
            if entry.length == 0:
                raise ArchiveError(
                    f"tile entry for z={z} x={x} y={y} has zero length"
                )
            return (
                h.tile_data_offset + entry.offset,
                entry.length,
                h.tile_compression,
            )
        raise ArchiveError("leaf directory nesting exceeds the 4-level limit")
