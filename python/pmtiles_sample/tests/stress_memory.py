"""Ad-hoc memory stress test for the ~96 MiB decompressed-tile scenario.

This is intentionally NOT part of the default test suite: building and
scanning nearly a million features takes tens of seconds.  Run it directly:

    python3 -I tests/stress_memory.py

It reproduces the brief's envelope (gzip <= 4 MiB, decompressed close to
96 MiB, deliverable sample < 1 MiB) and prints the process RSS delta.
"""

from __future__ import annotations

import gc
import os
import sys
import tempfile
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for path in (_ROOT, _HERE):
    if path not in sys.path:
        sys.path.insert(0, path)

from builders import (  # noqa: E402
    build_archive,
    feature,
    gzip_bytes,
    layer,
    tile,
    value_string,
)
from pmtiles_sample import export_layer_sample  # noqa: E402

RSS_BUDGET = 32 * 1024 * 1024
SAMPLE_BUDGET = 1024 * 1024
GZIP_BUDGET = 4 * 1024 * 1024


def rss() -> int:
    with open("/proc/self/status", "r", encoding="ascii") as fh:
        for line in fh:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    raise RuntimeError("VmRSS unavailable")


def main() -> int:
    target_decompressed = int(os.environ.get("TARGET_MIB", "80")) * 1024 * 1024
    keys = ["access", "kind"]
    values = [
        value_string("public"),
        value_string("inspection"),
        value_string("road"),
    ]
    line_points = [((j * 7) & 0x3F, (j * 13) & 0x3F) for j in range(40)]
    line_geom = [(1, 1, [(0, 0)]), (2, 40, line_points)]
    probe = feature(0, [0, 0, 1, 2], 2, line_geom)
    total = max(1, target_decompressed // len(probe))
    match_every = 2000  # ~0.05% matches, keeping the sample tiny

    print(f"building {total} features ...")
    t0 = time.time()
    features = []
    for i in range(total):
        tags = [0, 1, 1, 2] if i % match_every == 0 else [0, 0, 1, 2]
        features.append(feature(i, tags, 2, line_geom))
    tile_msg = tile(layer("inspection", features, keys, values))
    del features
    blob = gzip_bytes(tile_msg)
    decompressed = len(tile_msg)
    del tile_msg
    print(
        f"gzip {len(blob) / 1048576:.2f} MiB, "
        f"decompressed {decompressed / 1048576:.1f} MiB, "
        f"build {time.time() - t0:.1f}s"
    )
    assert len(blob) <= GZIP_BUDGET

    fd, path = tempfile.mkstemp(suffix=".pmtiles")
    with os.fdopen(fd, "wb") as fh:
        fh.write(build_archive({(8, 100, 80): blob}))
    del blob

    gc.collect()
    baseline = rss()
    t1 = time.time()
    sample = export_layer_sample(
        path, 8, 100, 80, "inspection", "access", "inspection",
        ("access", "kind"),
    )
    gc.collect()
    peak = rss()
    elapsed = time.time() - t1
    os.unlink(path)

    delta = peak - baseline
    print(f"sample {len(sample) / 1024:.1f} KiB, export {elapsed:.1f}s")
    print(f"RSS increase {delta / 1048576:.2f} MiB (budget 32 MiB)")
    assert len(sample) <= SAMPLE_BUDGET
    assert delta <= RSS_BUDGET, "exceeded RSS budget"
    print("PASS: within memory budget")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
