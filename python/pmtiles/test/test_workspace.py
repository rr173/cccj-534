"""Tests for the reopenable local PMTiles tile editing workspace.

These tests use only the standard library and the vendored ``pmtiles``
package.  The exact 2048-commit / 32 MiB acceptance scenario lives in
``/workspace/verify/run_acceptance.py`` and the SIGKILL recovery drill in
``/workspace/verify/run_crash.py``; this module keeps the fast behavioral
coverage next to the rest of the package tests.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pmtiles.tile import Compression, TileType, zxy_to_tileid  # noqa: E402
from pmtiles.writer import Writer  # noqa: E402
from pmtiles.workspace import (  # noqa: E402
    TileWorkspace,
    VersionExpired,
    InvalidBatch,
    WorkspaceClient,
    WorkspaceHTTPServer,
)

BLOCK = 4 * 1024
COORDS = [(8, 100 + i, 200) for i in range(4)]


def body(salt: str, index: int, size: int = BLOCK) -> bytes:
    fill = hashlib.sha512(f"{salt}-{index}".encode()).digest()
    return (fill * (size // len(fill) + 1))[:size]


def build_base(path: str, coords=COORDS) -> None:
    tiles = {zxy_to_tileid(z, x, y): body("base", i) for i, (z, x, y) in enumerate(coords)}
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
        {"name": "workspace-test-base"},
    )
    with open(path, "wb") as fh:
        fh.write(buf.getvalue())


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


class WorkspaceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="pmtiles-ws-test-")
        self.base = os.path.join(self.tmp, "base.pmtiles")
        self.root = os.path.join(self.tmp, "ws")
        build_base(self.base)
        self.ws = TileWorkspace.open(self.base, self.root)

    def tearDown(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_base_is_version_zero_and_unchanged(self) -> None:
        base_sha = sha256_file(self.base)
        snap = self.ws.open_snapshot(0)
        for i, coord in enumerate(COORDS):
            self.assertEqual(snap.get_tile(*coord), body("base", i))
        snap.close()
        self.assertEqual(self.ws.head_version, 0)
        self.assertEqual(sha256_file(self.base), base_sha)
        desc = self.ws.base.descriptor()
        self.assertEqual(desc["tile_type"], "MVT")
        self.assertEqual(desc["tile_compression"], "NONE")

    def test_atomic_multi_coordinate_batch_and_versions(self) -> None:
        new_coord = (8, 1, 1)
        v1 = self.ws.commit(
            [
                {"z": COORDS[0][0], "x": COORDS[0][1], "y": COORDS[0][2],
                 "action": "replace", "data": body("fix", 0)},
                {"z": new_coord[0], "x": new_coord[1], "y": new_coord[2],
                 "action": "add", "data": body("add", 0)},
            ]
        )
        self.assertEqual(v1, 1)
        self.assertEqual(self.ws.get_tile(1, *COORDS[0]), body("fix", 0))
        self.assertEqual(self.ws.get_tile(1, *new_coord), body("add", 0))
        # unmodified coordinate still comes from the base
        self.assertEqual(self.ws.get_tile(1, *COORDS[1]), body("base", 1))
        # version 0 is untouched
        self.assertEqual(self.ws.get_tile(0, *COORDS[0]), body("base", 0))

        v2 = self.ws.commit(
            [{"z": COORDS[1][0], "x": COORDS[1][1], "y": COORDS[1][2], "action": "remove"}]
        )
        self.assertEqual(v2, 2)
        self.assertIsNone(self.ws.get_tile(2, *COORDS[1]))
        self.assertEqual(self.ws.get_tile(1, *COORDS[1]), body("base", 1))

    def test_failed_batch_is_atomic(self) -> None:
        with self.assertRaises(InvalidBatch):
            self.ws.commit(
                [
                    {"z": 8, "x": 100, "y": 200, "data": b"a"},
                    {"z": 8, "x": 100, "y": 200, "data": b"b"},
                ]
            )
        self.assertEqual(self.ws.head_version, 0)
        with self.assertRaises(InvalidBatch):
            self.ws.commit(
                [{"z": 8, "x": 100, "y": 200, "data": b"abc",
                  "sha256": "0" * 64}]
            )
        self.assertEqual(self.ws.head_version, 0)
        # nothing partial was left in the version directory
        self.assertEqual(
            [n for n in os.listdir(os.path.join(self.root, "versions")) if n.endswith(".json")],
            [],
        )

    def test_snapshot_pinned_across_later_commits_and_compaction(self) -> None:
        for i in range(60):
            coord = COORDS[i % 4]
            self.ws.commit(
                [{"z": coord[0], "x": coord[1], "y": coord[2],
                  "action": "replace", "data": body("roll", i, 8192)}]
            )
        old = self.ws.open_snapshot(30)
        # v30 state for coord c: latest roll index <= 29 with i%4==c
        expected_v30 = {}
        for c in range(4):
            idx = max(i for i in range(30) if i % 4 == c)
            expected_v30[c] = body("roll", idx, 8192)
        for c, coord in enumerate(COORDS):
            self.assertEqual(old.get_tile(*coord), expected_v30[c])

        report = self.ws.compact(40)
        self.assertEqual(self.ws.checkpoint_version, 40)
        self.assertGreaterEqual(report["deleted_versions"], 39)

        # the old snapshot still serves v30 even though v30 is expired for new
        for c, coord in enumerate(COORDS):
            self.assertEqual(old.get_tile(*coord), expected_v30[c])
        old.close()

        with self.assertRaises(VersionExpired):
            self.ws.open_snapshot(39)
        with self.assertRaises(VersionExpired):
            self.ws.open_snapshot(0)

        cp = self.ws.open_snapshot(40)
        for c, coord in enumerate(COORDS):
            idx = max(i for i in range(40) if i % 4 == c)
            self.assertEqual(cp.get_tile(*coord), body("roll", idx, 8192))
        cp.close()

        head_snap = self.ws.open_snapshot(60)
        for c, coord in enumerate(COORDS):
            idx = max(i for i in range(60) if i % 4 == c)
            self.assertEqual(head_snap.get_tile(*coord), body("roll", idx, 8192))
        head_snap.close()

        # checkpoint is monotonic
        again = self.ws.set_retention_start(10)
        self.assertFalse(again["advanced"])
        self.assertEqual(self.ws.checkpoint_version, 40)
        with self.assertRaises(Exception):
            self.ws.set_retention_start(10, strict=True)

    def test_reopen_preserves_commits_and_checkpoint(self) -> None:
        self.ws.commit(
            [{"z": COORDS[0][0], "x": COORDS[0][1], "y": COORDS[0][2],
              "action": "put", "data": body("persist", 0)}]
        )
        self.ws.set_retention_start(1)
        self.ws.close()
        self.ws = TileWorkspace.open(self.base, self.root)
        self.assertEqual(self.ws.head_version, 1)
        self.assertEqual(self.ws.checkpoint_version, 1)
        self.assertEqual(self.ws.get_tile(1, *COORDS[0]), body("persist", 0))
        snap = self.ws.open_snapshot(1)
        self.assertEqual(snap.get_tile(*COORDS[0]), body("persist", 0))
        snap.close()
        v = self.ws.commit(
            [{"z": COORDS[1][0], "x": COORDS[1][1], "y": COORDS[1][2],
              "action": "remove"}]
        )
        self.assertEqual(v, 2)
        self.assertIsNone(self.ws.get_tile(2, *COORDS[1]))

    def test_http_server_and_client(self) -> None:
        server = WorkspaceHTTPServer(("127.0.0.1", 0), self.ws)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        client = WorkspaceClient(f"http://127.0.0.1:{port}", timeout=20)
        try:
            self.assertTrue(client.health()["ok"])
            tile = body("http", 0)
            v = client.commit(
                [{"z": COORDS[0][0], "x": COORDS[0][1], "y": COORDS[0][2],
                  "action": "put", "data": tile}]
            )
            self.assertEqual(v, 1)
            self.assertEqual(client.get_tile(1, *COORDS[0]), tile)
            snap = client.open_snapshot(1)
            self.assertEqual(snap.get_tile(*COORDS[0]), tile)
            self.assertEqual(snap.get_tile(*COORDS[1]), body("base", 1))
            snap.close()
            client.set_retention_start(1)
            report = client.compact(1, wait=True)
            self.assertEqual(report["checkpoint"], 1)
            with self.assertRaises(Exception):
                client.open_snapshot(0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
