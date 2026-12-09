"""A size-constrained scenario resembling the publishing workload.

Two archives share no more than 64 MiB of unique, poorly compressible bodies
and hold fewer than 32,768 coordinates.  The totals below are checked against
what the sources actually serve, not against the archive sizes.
"""

import hashlib
import io
import os
import resource
import tempfile
import time
import unittest

from pmtiles.patch import PatchError, apply_patch
from pmtiles.reader import MemorySource, Reader, all_tiles
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer

BLOCK = 64 * 1024
BASE_BLOCKS = 512
PATCH_BLOCKS = 512
COORDS = [(8, x, y) for y in range(128) for x in range(128)]
PATCH_COORDS = COORDS[:8192]
TRANSFER_LIMIT = 70 * 1024 * 1024
MEMORY_LIMIT_KB = 40 * 1024


def body(salt, index):
    # 64 KiB blocks that do not compress and are unique per (salt, index)
    fill = hashlib.sha512(b"%s-%d" % (salt, index)).digest()
    return (fill * (BLOCK // len(fill) + 1))[:BLOCK]


def build(tiles):
    buf = io.BytesIO()
    writer = Writer(buf)
    for tile_id in sorted(tiles):
        writer.write_tile(tile_id, tiles[tile_id])
    writer.finalize(
        {
            "tile_compression": Compression.NONE,
            "tile_type": TileType.MVT,
            "min_zoom": 8,
            "max_zoom": 8,
        },
        {"name": "capacity"},
    )
    return buf.getvalue()


class CountingSource:
    def __init__(self, data):
        self.data = data
        self.served = 0

    def get_bytes(self, offset, length):
        chunk = self.data[offset : offset + length]
        self.served += len(chunk)
        return chunk


class TestCapacity(unittest.TestCase):
    def test_bounded_transfer_and_memory(self):
        base_bodies = [body(b"base", i) for i in range(BASE_BLOCKS)]
        patch_bodies = [body(b"patch", i) for i in range(PATCH_BLOCKS)]

        base_tiles = {
            zxy_to_tileid(z, x, y): base_bodies[(x + y * 128) // 32]
            for (z, x, y) in COORDS
        }
        patch_tiles = {
            zxy_to_tileid(z, x, y): patch_bodies[(x + y * 128) // 32]
            for (z, x, y) in PATCH_COORDS
        }
        base = build(base_tiles)
        patch = build(patch_tiles)

        manifest = []
        for i, (z, x, y) in enumerate(PATCH_COORDS):
            expected = base_tiles[zxy_to_tileid(z, x, y)]
            if i % 3 == 0:
                digest = hashlib.sha256(b"out-of-date").hexdigest()
            else:
                digest = hashlib.sha256(expected).hexdigest()
            manifest.append(
                {
                    "z": z,
                    "x": x,
                    "y": y,
                    "action": "replace",
                    "expected_sha256": digest,
                }
            )
        for z, x, y in COORDS[8192:16384]:
            expected = base_tiles[zxy_to_tileid(z, x, y)]
            digest = hashlib.sha256(expected).hexdigest()
            if (x + y) % 5 == 0:
                digest = hashlib.sha256(b"already-changed").hexdigest()
            manifest.append(
                {"z": z, "x": x, "y": y, "action": "remove", "expected_sha256": digest}
            )

        work = tempfile.mkdtemp(prefix="pmtiles-capacity-")
        out = os.path.join(work, "delivery.pmtiles")
        base_source = CountingSource(base)
        patch_source = CountingSource(patch)
        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        started = time.time()
        try:
            result = apply_patch(base_source, patch_source, manifest, out)
            after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

            self.assertLessEqual(
                base_source.served + patch_source.served, TRANSFER_LIMIT
            )
            self.assertLessEqual(after - before, MEMORY_LIMIT_KB)
            self.assertGreater(result["applied_count"], 0)
            self.assertGreater(result["conflict_count"], 0)
            self.assertGreaterEqual(result["tile_count"], 1)

            with open(out, "rb") as fh:
                reader = Reader(MemorySource(fh.read()))
            coords = [coord for coord, _ in all_tiles(reader.get_bytes)]
            self.assertEqual(len(coords), len(set(coords)))
            self.assertEqual(len(coords), result["tile_count"])
            self.assertEqual(reader.metadata(), {"name": "capacity"})
            self.assertEqual(reader.header()["min_zoom"], 8)
            self.assertEqual(reader.header()["max_zoom"], 8)
        finally:
            if os.path.exists(out):
                os.remove(out)
            os.rmdir(work)


if __name__ == "__main__":
    unittest.main()
