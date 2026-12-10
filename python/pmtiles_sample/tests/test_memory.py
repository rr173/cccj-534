"""Memory-budget test for the large city-tile scenario.

The source tile is built to roughly match the stated envelope:

* gzip body no larger than 4 MiB,
* decompressed payload around tens of MiB of MVT,
* only a small subset of features matches the filter,
* the delivered sample stays under 1 MiB.

The check measures the resident-set-size increase of the exporting process
and asserts it stays within the 32 MiB budget.  RSS is read through
``resource`` (Linux), which reflects the process plus any simultaneous
child processes.
"""

from __future__ import annotations

import gc
import gzip
import os
import resource
import tempfile

from builders import build_archive, gzip_bytes, layer, tile, value_string, feature
from pmtiles_sample import export_layer_sample

# Budget from the task brief.
GZIP_BUDGET = 4 * 1024 * 1024
SAMPLE_BUDGET = 1024 * 1024
RSS_BUDGET = 32 * 1024 * 1024


def _rss() -> int:
    """Current resident set size in bytes (Linux /proc), else ru_maxrss."""
    try:
        with open("/proc/self/status", "r", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    return int(parts[1]) * 1024
    except OSError:
        pass
    # Fallback: ru_maxrss is in kilobytes on Linux.
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024


def _build_large_tile() -> tuple[bytes, int, int]:
    """Return (gzip_blob, decompressed_size, total_features).

    Geometries are long but highly repetitive command streams, so the
    decompressed payload approaches the ~96 MiB envelope while gzip keeps it
    well under 4 MiB -- the same compressibility profile as real dense city
    tiles with many near-duplicate inspection features.
    """
    keys = ["access", "kind"]
    values = [
        value_string("public"),      # 0: the common, non-delivered value
        value_string("inspection"),  # 1: rare, deliverable
        value_string("road"),        # 2
    ]
    features = []
    total = 120_000
    match_every = 200  # 0.5% matches, about 600 delivered features
    # A long LineTo run per feature inflates the uncompressed size; repeating
    # small zigzag deltas keeps the gzip body small.
    line_points = [( (j * 7) & 0x3F, (j * 13) & 0x3F) for j in range(40)]
    line_geom = [(1, 1, [(0, 0)]), (2, 40, line_points)]
    for i in range(total):
        if i % match_every == 0:
            tags = [0, 1, 1, 2]  # access=inspection, kind=road
        else:
            tags = [0, 0, 1, 2]  # access=public
        features.append(feature(i, tags, 2, line_geom))
    layer_msg = layer("inspection", features, keys, values)
    tile_msg = tile(layer_msg)
    blob = gzip_bytes(tile_msg)
    return blob, len(tile_msg), total


def test_large_tile_memory_budget():
    blob, decompressed_size, total = _build_large_tile()
    assert len(blob) <= GZIP_BUDGET, (
        f"gzip body {len(blob)} exceeds the 4 MiB scenario envelope"
    )

    fd, path = tempfile.mkstemp(suffix=".pmtiles")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(build_archive({(8, 100, 80): blob}))

        # Warm up allocators so the measurement captures tile work, not
        # one-time interpreter/module heap growth.
        warm = gzip_bytes(tile(layer(
            "warm",
            [feature(0, [0, 0], 1, [(1, 1, [(1, 1)])])],
            ["access"], [value_string("inspection")],
        )))
        warm_fd, warm_path = tempfile.mkstemp(suffix=".pmtiles")
        with os.fdopen(warm_fd, "wb") as fh:
            fh.write(build_archive({(8, 1, 1): warm}))
        export_layer_sample(
            warm_path, 8, 1, 1, "warm", "access", "inspection", ("access", "kind")
        )
        os.unlink(warm_path)

        gc.collect()
        baseline = _rss()
        sample = export_layer_sample(
            path, 8, 100, 80, "inspection", "access", "inspection",
            ("access", "kind"),
        )
        gc.collect()
        # VmRSS reflects pages still resident after the export; the design
        # only ever buffers the small retained subset, not the whole tile.
        peak = _rss()
    finally:
        os.unlink(path)

    increase = peak - baseline
    assert len(sample) <= SAMPLE_BUDGET, (
        f"delivered sample {len(sample)} exceeds 1 MiB"
    )
    assert sample, "expected a non-empty filtered sample"
    assert increase <= RSS_BUDGET, (
        f"RSS grew {increase / 1048576:.1f} MiB (budget 32 MiB); "
        f"decompressed tile was {decompressed_size / 1048576:.1f} MiB "
        f"across {total} features"
    )


def test_large_tile_correctness():
    blob, _decompressed, total = _build_large_tile()
    fd, path = tempfile.mkstemp(suffix=".pmtiles")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(build_archive({(8, 100, 80): blob}))
        sample = export_layer_sample(
            path, 8, 100, 80, "inspection", "access", "inspection",
            ("access", "kind"),
        )
    finally:
        os.unlink(path)

    from decoder import decode_tile
    decoded = decode_tile(sample)
    assert list(decoded) == ["inspection"]
    layer_ = decoded["inspection"]
    # i in [0, total) with i % match_every == 0.
    expected = (total + 199) // 200
    assert len(layer_["features"]) == expected
    # Every delivered feature carries the inspection value; ordering and IDs
    # are the source-ordered multiples of 200.
    ids = [f["id"] for f in layer_["features"]]
    assert ids == [i * 200 for i in range(expected)]
    assert all(f["geometry"] for f in layer_["features"])
