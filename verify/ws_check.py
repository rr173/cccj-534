"""Shared helpers for the tile-workspace acceptance/crash checks.

These scripts are part of the delivered verification tooling (not the
workspace implementation).  They deliberately use only the standard library
plus the vendored ``pmtiles`` package under /workspace/python/pmtiles.
"""

from __future__ import annotations

import hashlib
import io
import os
import sys
import tempfile

PMTILES_PARENT = "/workspace/python/pmtiles"
WORKSPACE_ROOT = "/workspace"
for _p in (PMTILES_PARENT, WORKSPACE_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pmtiles.tile import Compression, TileType, zxy_to_tileid  # noqa: E402
from pmtiles.writer import Writer  # noqa: E402
from pmtiles.workspace import measure_workspace_disk  # noqa: E402

BLOCK = 64 * 1024
MIB = 1024 * 1024
DISK_BUDGET = 32 * MIB

# Eight fixed coordinates at zoom 8 (inside the 256x256 z8 grid).
COORDS = [(8, 100 + i, 200 + (i % 4)) for i in range(8)]


def body(salt: bytes | str, index: int, block: int = BLOCK) -> bytes:
    """Deterministic, unique, poorly compressible block of ``block`` bytes."""
    fill = hashlib.sha512(
        b"%s-%d" % (salt if isinstance(salt, bytes) else salt.encode(), index)
    ).digest()
    return (fill * (block // len(fill) + 1))[:block]


def build_base(path: str, coords=COORDS, *, block: int = BLOCK,
               tile_compression: Compression = Compression.NONE,
               tile_type: TileType = TileType.MVT,
               base_salt: str = "base") -> str:
    """Build a local PMTiles v3 base with one distinct block per coordinate."""
    tiles = {}
    for i, (z, x, y) in enumerate(coords):
        tiles[zxy_to_tileid(z, x, y)] = body(base_salt, i, block)
    buf = io.BytesIO()
    writer = Writer(buf)
    for tile_id in sorted(tiles):
        writer.write_tile(tile_id, tiles[tile_id])
    writer.finalize(
        {
            "tile_compression": tile_compression,
            "tile_type": tile_type,
            "min_zoom": min(c[0] for c in coords),
            "max_zoom": max(c[0] for c in coords),
        },
        {"name": "field-base", "coords": len(coords)},
    )
    data = buf.getvalue()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def make_tmp_dir(prefix: str = "ws-accept-") -> str:
    os.makedirs("/workspace/tmp", exist_ok=True)
    return tempfile.mkdtemp(prefix=prefix, dir="/workspace/tmp")


def disk_report(root: str, pids=None) -> dict:
    return measure_workspace_disk(root, pids)


def human(n: int) -> str:
    return f"{n / MIB:.3f} MiB"
