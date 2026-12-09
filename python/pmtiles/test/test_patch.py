import gzip
import hashlib
import io
import json
import os
import tempfile
import unittest

from pmtiles.patch import PatchError, apply_patch
from pmtiles.reader import MemorySource, Reader, all_tiles
from pmtiles.tile import (
    Compression,
    Entry,
    TileType,
    deserialize_directory,
    deserialize_header,
    serialize_directory,
    serialize_header,
    zxy_to_tileid,
)
from pmtiles.writer import Writer


def make_archive(tiles, metadata=None, header=None):
    buf = io.BytesIO()
    writer = Writer(buf)
    for tile_id in sorted(tiles):
        writer.write_tile(tile_id, tiles[tile_id])
    base_header = {
        "tile_compression": Compression.GZIP,
        "tile_type": TileType.MVT,
        "min_zoom": 0,
        "max_zoom": 3,
    }
    if header:
        base_header.update(header)
    if not tiles:
        # the stock writer refuses to finalize an archive without tiles, so a
        # minimal, reader-compatible empty archive is assembled directly
        return empty_archive(metadata or {"name": "base"}, base_header)
    writer.finalize(base_header, metadata if metadata is not None else {"name": "base"})
    return buf.getvalue()


def empty_archive(metadata, header):
    meta = gzip.compress(json.dumps(metadata).encode(), mtime=0)
    root = serialize_directory([])
    h = dict(header)
    h.update({
        "root_offset": 127,
        "root_length": len(root),
        "metadata_offset": 127 + len(root),
        "metadata_length": len(meta),
        "leaf_directory_offset": 127 + len(root) + len(meta),
        "leaf_directory_length": 0,
        "tile_data_offset": 127 + len(root) + len(meta),
        "tile_data_length": 0,
        "addressed_tiles_count": 0,
        "tile_entries_count": 0,
        "tile_contents_count": 0,
        "clustered": True,
        "internal_compression": Compression.GZIP,
        "min_zoom": h.get("min_zoom", 0),
        "max_zoom": h.get("max_zoom", 0),
    })
    return serialize_header(h) + root + meta


def sha(data):
    return hashlib.sha256(data).hexdigest()


class TestPatch(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pmtiles-patch-test-")
        self.out = os.path.join(self.dir, "out.pmtiles")

    def tearDown(self):
        if os.path.exists(self.out):
            os.remove(self.out)
        os.rmdir(self.dir)

    def apply(self, base, patch, manifest):
        return apply_patch(base, patch, manifest, self.out)

    def test_replace_and_remove(self):
        base = make_archive(
            {
                zxy_to_tileid(0, 0, 0): b"a",
                zxy_to_tileid(1, 0, 0): b"b",
                zxy_to_tileid(1, 1, 1): b"c",
            }
        )
        patch = make_archive({zxy_to_tileid(1, 0, 0): b"new"})
        manifest = [
            {
                "z": 1,
                "x": 0,
                "y": 0,
                "action": "replace",
                "expected_sha256": sha(b"b"),
            },
            {
                "z": 1,
                "x": 1,
                "y": 1,
                "action": "remove",
                "expected_sha256": sha(b"c"),
            },
        ]
        result = self.apply(base, patch, manifest)
        self.assertEqual(result["conflict_count"], 0)
        self.assertEqual(result["applied_count"], 2)
        with open(self.out, "rb") as fh:
            data = fh.read()
        reader = Reader(MemorySource(data))
        self.assertEqual(reader.metadata()["name"], "base")
        self.assertEqual(reader.get(0, 0, 0), b"a")
        self.assertEqual(reader.get(1, 0, 0), b"new")
        self.assertIsNone(reader.get(1, 1, 1))
        self.assertEqual(list(all_tiles(reader.get_bytes)), [((0, 0, 0), b"a"), ((1, 0, 0), b"new")])

    def test_conflict_keeps_original(self):
        base = make_archive({zxy_to_tileid(1, 0, 0): b"b"})
        patch = make_archive({zxy_to_tileid(1, 0, 0): b"new"})
        result = self.apply(
            base,
            patch,
            [{"z": 1, "x": 0, "y": 0, "action": "replace", "expected_sha256": sha(b"z")}],
        )
        self.assertEqual(result["conflict_count"], 1)
        self.assertEqual(result["conflicts"][0]["actual_sha256"], sha(b"b"))
        with open(self.out, "rb") as fh:
            reader = Reader(MemorySource(fh.read()))
        self.assertEqual(reader.get(1, 0, 0), b"b")

    def test_conflict_missing(self):
        base = make_archive({zxy_to_tileid(1, 0, 0): b"b"})
        patch = make_archive({zxy_to_tileid(1, 0, 0): b"new"})
        result = self.apply(
            base,
            patch,
            [{"z": 1, "x": 0, "y": 0, "action": "replace", "expected_sha256": None}],
        )
        self.assertEqual(result["conflict_count"], 1)
        self.assertEqual(result["conflicts"][0]["actual"], sha(b"b"))
        with open(self.out, "rb") as fh:
            reader = Reader(MemorySource(fh.read()))
        self.assertEqual(reader.get(1, 0, 0), b"b")

    def test_shared_body_only_one_coordinate_changes(self):
        base = make_archive(
            {zxy_to_tileid(2, 0, 0): b"x", zxy_to_tileid(2, 1, 0): b"x"}
        )
        patch = make_archive({zxy_to_tileid(2, 1, 0): b"y"})
        result = self.apply(
            base,
            patch,
            [{"z": 2, "x": 1, "y": 0, "action": "replace", "expected_sha256": sha(b"x")}],
        )
        with open(self.out, "rb") as fh:
            reader = Reader(MemorySource(fh.read()))
        self.assertEqual(reader.get(2, 0, 0), b"x")
        self.assertEqual(reader.get(2, 1, 0), b"y")
        self.assertEqual(result["tile_contents_count"], 2)

    def test_addition_when_base_missing(self):
        base = make_archive({zxy_to_tileid(0, 0, 0): b"a"})
        patch = make_archive({zxy_to_tileid(3, 1, 1): b"added"})
        result = self.apply(
            base,
            patch,
            [{"z": 3, "x": 1, "y": 1, "action": "replace", "expected_sha256": None}],
        )
        self.assertEqual(result["applied_count"], 1)
        with open(self.out, "rb") as fh:
            reader = Reader(MemorySource(fh.read()))
        self.assertEqual(reader.get(0, 0, 0), b"a")
        self.assertEqual(reader.get(3, 1, 1), b"added")
        self.assertEqual(reader.header()["max_zoom"], 3)

    def test_listed_replace_missing_from_patch(self):
        base = make_archive({zxy_to_tileid(2, 0, 0): b"a"})
        patch = empty_archive(
            {"name": "p"},
            {"tile_compression": Compression.GZIP, "tile_type": TileType.MVT},
        )
        with self.assertRaises(PatchError) as ctx:
            self.apply(
                base,
                patch,
                [{"z": 2, "x": 0, "y": 0, "action": "replace", "expected_sha256": sha(b"a")}],
            )
        self.assertIn("2/0/0", str(ctx.exception))
        self.assertFalse(os.path.exists(self.out))

    def test_patch_body_mismatch_with_declared_digest(self):
        base = make_archive({zxy_to_tileid(0, 0, 0): b"a"})
        patch = make_archive({zxy_to_tileid(0, 0, 0): b"b"})
        with self.assertRaises(PatchError):
            self.apply(
                base,
                patch,
                [{"z": 0, "x": 0, "y": 0, "action": "replace",
                  "expected_sha256": None, "new_sha256": sha(b"c")}],
            )
        self.assertFalse(os.path.exists(self.out))

    def test_patch_coordinate_not_in_manifest(self):
        base = make_archive({zxy_to_tileid(1, 0, 0): b"b"})
        patch = make_archive({zxy_to_tileid(1, 0, 0): b"new", zxy_to_tileid(2, 0, 0): b"extra"})
        with self.assertRaises(PatchError) as ctx:
            self.apply(base, patch, [{"z": 1, "x": 0, "y": 0, "action": "replace", "expected_sha256": sha(b"b")}])
        self.assertIn("patch archive", str(ctx.exception))
        self.assertFalse(os.path.exists(self.out))

    def test_removal_with_patch_tile_fails(self):
        base = make_archive({zxy_to_tileid(1, 0, 0): b"b"})
        patch = make_archive({zxy_to_tileid(1, 0, 0): b"new"})
        with self.assertRaises(PatchError):
            self.apply(base, patch, [{"z": 1, "x": 0, "y": 0, "action": "remove", "expected_sha256": sha(b"b")}])
        self.assertFalse(os.path.exists(self.out))

    def test_manifest_duplicate_coordinate(self):
        base = make_archive({zxy_to_tileid(1, 0, 0): b"b"})
        patch = make_archive({zxy_to_tileid(1, 0, 0): b"new"})
        with self.assertRaises(PatchError):
            self.apply(
                base,
                patch,
                [
                    {"z": 1, "x": 0, "y": 0, "action": "replace", "expected_sha256": sha(b"b")},
                    {"z": 1, "x": 0, "y": 0, "action": "replace", "expected_sha256": sha(b"b")},
                ],
            )

    def test_empty_result_fails(self):
        base = make_archive({zxy_to_tileid(1, 0, 0): b"b"})
        patch = empty_archive(
            {"name": "p"},
            {"tile_compression": Compression.GZIP, "tile_type": TileType.MVT},
        )
        with self.assertRaises(PatchError):
            self.apply(base, patch, [{"z": 1, "x": 0, "y": 0, "action": "remove", "expected_sha256": sha(b"b")}])
        self.assertFalse(os.path.exists(self.out))

    def test_bad_magic(self):
        base = "NOTPMTS".encode() + b"\x03" + b"\x00" * 200
        patch = empty_archive(
            {"name": "p"},
            {"tile_compression": Compression.GZIP, "tile_type": TileType.MVT},
        )
        with self.assertRaises(PatchError) as ctx:
            self.apply(base, patch, [])
        self.assertIn("magic", str(ctx.exception))

    def test_wrong_version(self):
        base = make_archive({zxy_to_tileid(0, 0, 0): b"a"})
        base = base[:7] + b"\x04" + base[8:]
        with self.assertRaises(PatchError) as ctx:
            self.apply(base, empty_archive({"name": "p"}, {"tile_compression": Compression.GZIP, "tile_type": TileType.MVT}), [])
        self.assertIn("version", str(ctx.exception))

    def test_truncated_root(self):
        base = make_archive({zxy_to_tileid(0, 0, 0): b"a"})
        h = deserialize_header(base[:127])
        cut = base[: h["root_offset"] + h["root_length"] - 3]
        with self.assertRaises(PatchError) as ctx:
            self.apply(cut, empty_archive({"name": "p"}, {"tile_compression": Compression.GZIP, "tile_type": TileType.MVT}), [])
        self.assertIn("root", str(ctx.exception))

    def test_reference_outside_section(self):
        base = make_archive({zxy_to_tileid(0, 0, 0): b"a"})
        header = deserialize_header(base[:127])
        header["tile_data_length"] = 0
        bad = serialize_header(header) + base[127:]
        with self.assertRaises(PatchError) as ctx:
            self.apply(bad, empty_archive({"name": "p"}, {"tile_compression": Compression.GZIP, "tile_type": TileType.MVT}), [])
        self.assertIn("tile data", str(ctx.exception))

    def test_invalid_directory_integer(self):
        base = make_archive({zxy_to_tileid(0, 0, 0): b"a"})
        h = deserialize_header(base[:127])
        broken = serialize_header(dict(h, root_length=h["root_length"] + 1)) + base[127:]
        with self.assertRaises(PatchError):
            self.apply(broken, empty_archive({"name": "p"}, {"tile_compression": Compression.GZIP, "tile_type": TileType.MVT}), [])

    def test_duplicate_records_in_archive(self):
        base = make_archive({zxy_to_tileid(0, 0, 0): b"a", zxy_to_tileid(1, 0, 0): b"b"})
        h = deserialize_header(base[:127])
        raw = base[h["root_offset"] : h["root_offset"] + h["root_length"]]
        entries = deserialize_directory(raw)
        dupes = [
            Entry(entries[0].tile_id, entries[0].offset, entries[0].length, 1),
            Entry(entries[0].tile_id, entries[0].offset, entries[0].length, 1),
        ]
        new_root = serialize_directory(dupes)
        tiles = base[h["tile_data_offset"] :]
        meta = base[h["metadata_offset"] : h["metadata_offset"] + h["metadata_length"]]
        bad_header = dict(h, root_length=len(new_root), metadata_offset=127 + len(new_root))
        bad_header["tile_data_offset"] = bad_header["metadata_offset"] + len(meta)
        bad_header["leaf_directory_offset"] = bad_header["metadata_offset"] + len(meta)
        broken = serialize_header(bad_header) + new_root + meta + tiles
        with self.assertRaises(PatchError) as ctx:
            self.apply(broken, empty_archive({"name": "p"}, {"tile_compression": Compression.GZIP, "tile_type": TileType.MVT}), [])
        self.assertIn("more than one record", str(ctx.exception))

if __name__ == "__main__":
    unittest.main()
