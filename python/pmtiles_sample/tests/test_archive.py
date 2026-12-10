"""Tests for PMTiles v3 archive navigation and header validation."""

from __future__ import annotations

import gzip
import os
import tempfile

from builders import build_archive, feature, gzip_bytes, layer, tile, value_string
from pmtiles_sample import (
    ArchiveError,
    TileNotFoundError,
    export_layer_sample,
)
from pmtiles_sample.archive import (
    PMTilesArchive,
    find_tile,
    zxy_to_tileid,
    Entry,
)
from pmtiles_sample.wire import RangeReader


def _write(blob: bytes) -> str:
    fd, path = tempfile.mkstemp(suffix=".pmtiles")
    with os.fdopen(fd, "wb") as fh:
        fh.write(blob)
    return path


def _source(fh):
    def read_range(offset: int, length: int) -> bytes:
        fh.seek(offset)
        return fh.read(length)

    return read_range


def _simple_tile(marker: str) -> bytes:
    return tile(
        layer(
            "roads",
            [feature(1, [0, 0], 1, [(1, 1, [(1, 1)])])],
            ["access"], [value_string(marker)],
        )
    )


def test_hilbert_tileid_matches_known_values():
    assert zxy_to_tileid(0, 0, 0) == 0
    assert zxy_to_tileid(1, 0, 0) == 1
    assert zxy_to_tileid(1, 0, 1) == 2
    assert zxy_to_tileid(1, 1, 1) == 3
    assert zxy_to_tileid(1, 1, 0) == 4


def test_find_tile_run_length_semantics():
    entries = [
        Entry(tile_id=5, offset=0, length=10, run_length=3),
        Entry(tile_id=9, offset=10, length=4, run_length=1),
    ]
    assert find_tile(entries, 5).run_length == 3
    assert find_tile(entries, 6).offset == 0
    assert find_tile(entries, 7).length == 10
    assert find_tile(entries, 9).run_length == 1
    assert find_tile(entries, 8) is None


def _open(path):
    fh = open(path, "rb")

    def source(offset, length):
        fh.seek(offset)
        return fh.read(length)

    return fh, source


def test_basic_archive_roundtrip():
    blob = build_archive({(2, 1, 1): gzip_bytes(_simple_tile("x"))})
    path = _write(blob)
    fh = None
    try:
        fh, source = _open(path)
        pm = PMTilesArchive(source)
        offset, length, compression = pm.locate(2, 1, 1)
        assert compression == 2
        assert length > 0
    finally:
        if fh:
            fh.close()
        os.unlink(path)


def test_missing_tile_raises_not_found():
    blob = build_archive({(2, 1, 1): gzip_bytes(_simple_tile("x"))})
    path = _write(blob)
    try:
        try:
            export_layer_sample(
                path, 2, 2, 2, "roads", "access", "x", ("access",)
            )
        except TileNotFoundError as exc:
            assert (exc.z, exc.x, exc.y) == (2, 2, 2)
        else:
            raise AssertionError("expected TileNotFoundError")
    finally:
        os.unlink(path)


def test_bad_magic_rejected():
    blob = bytearray(build_archive({(1, 0, 0): gzip_bytes(_simple_tile("x"))}))
    blob[0] = ord("X")
    path = _write(bytes(blob))
    try:
        with open(path, "rb") as fh:
            try:
                PMTilesArchive(_source(fh))
            except ArchiveError:
                pass
            else:
                raise AssertionError("expected ArchiveError")
    finally:
        os.unlink(path)


def test_unsupported_spec_version_rejected():
    blob = bytearray(build_archive({(1, 0, 0): gzip_bytes(_simple_tile("x"))}))
    blob[7] = 4
    path = _write(bytes(blob))
    try:
        with open(path, "rb") as fh:
            try:
                PMTilesArchive(_source(fh))
            except ArchiveError:
                pass
            else:
                raise AssertionError("expected ArchiveError")
    finally:
        os.unlink(path)


def test_non_mvt_tile_type_rejected():
    blob = bytearray(build_archive({(1, 0, 0): gzip_bytes(_simple_tile("x"))}))
    blob[99] = 2  # PNG
    path = _write(bytes(blob))
    try:
        with open(path, "rb") as fh:
            try:
                PMTilesArchive(_source(fh))
            except ArchiveError:
                pass
            else:
                raise AssertionError("expected ArchiveError")
    finally:
        os.unlink(path)


def test_short_archive_rejected():
    path = _write(b"PMTiles\x03")
    try:
        with open(path, "rb") as fh:
            try:
                PMTilesArchive(_source(fh))
            except ArchiveError:
                pass
            else:
                raise AssertionError("expected ArchiveError")
    finally:
        os.unlink(path)


def test_leaf_directory_followed():
    """Build an archive whose root points at one leaf directory."""
    from builders import varint, _directory  # reuse directory encoder

    tile_blob = gzip_bytes(_simple_tile("leaf"))
    from pmtiles_sample.archive import zxy_to_tileid

    tile_id = zxy_to_tileid(3, 4, 2)
    # Leaf directory holds the real tile entry (run_length=1).
    leaf_entry = [(tile_id, 1, len(tile_blob), 0)]
    leaf_bytes = _directory(leaf_entry)
    # Root entry is a leaf pointer (run_length=0, offset relative to leaf
    # directory section).
    root_entry = [(tile_id, 0, len(leaf_bytes), 0)]
    root_bytes = _directory(root_entry)

    header = bytearray(127)
    header[0:7] = b"PMTiles"
    header[7] = 3
    root_offset = 127
    leaf_offset = root_offset + len(root_bytes)
    tile_data_offset = leaf_offset + len(leaf_bytes)

    def u64(pos, value):
        header[pos:pos + 8] = value.to_bytes(8, "little")

    u64(8, root_offset)
    u64(16, len(root_bytes))
    u64(40, leaf_offset)
    u64(48, len(leaf_bytes))
    u64(56, tile_data_offset)
    u64(64, len(tile_blob))
    u64(72, 1)
    u64(80, 1)
    u64(88, 1)
    header[96] = 1
    header[97] = 2
    header[98] = 2
    header[99] = 1
    header[100] = 0
    header[101] = 15
    archive = (
        bytes(header) + root_bytes + leaf_bytes + tile_blob
    )
    path = _write(archive)
    try:
        out = export_layer_sample(
            path, 3, 4, 2, "roads", "access", "leaf", ("access",)
        )
        assert out
    finally:
        os.unlink(path)
