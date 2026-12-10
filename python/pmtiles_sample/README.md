# pmtiles-sample

Export a single XYZ tile from an **unmodified PMTiles v3** archive as a
**filtered, uncompressed MVT v2** sample suitable for handing to an external
annotation team.

The tool reads a tile (plain or gzip-compressed), keeps only the features of
one named layer whose string attribute exactly matches a requested value,
restricts the delivered attribute names to an allow-list, and writes a fresh,
standard MVT tile that any normal MVT reader can open.

## What it guarantees

* Only features in the named layer with the attribute equal (exact string
  match) to the requested value are delivered; their relative order,
  geometry, original feature IDs and MVT value types are preserved.
* The filter attribute is returned **only if** it is also in the allow-list.
* Output keys/values contain nothing beyond what the delivered features
  actually reference. Layers without a deliverable feature are omitted.
* A coordinate that exists but has no deliverable feature yields a legal
  empty MVT (`b""`); a coordinate absent from the archive raises
  `TileNotFoundError` instead — the two cases are always distinguishable.
* The whole tile is validated, including filtered-out layers and features.
  Malformed gzip, truncated protobuf fields, out-of-range tag indices or
  unpaired tags raise `TileContentError` naming the coordinate and the
  failing part. No partial sample is returned, and a later export in the same
  process still works.
* Both stored gzip and uncompressed tile bodies are supported.
* Streaming design: the decompressed tile is never fully materialised. The
  working set is bounded by the delivered sample, not the source tile size.

## Installation

The package uses only the Python standard library.

```sh
pip install .
```

## Library use

```python
from pmtiles_sample import export_layer_sample, TileNotFoundError

sample = export_layer_sample(
    "city.pmtiles",
    z=8, x=138, y=91,
    layer="inspection",
    attribute="access",
    value="private",
    allowed_attributes=("access", "kind", "road_class"),
)
# sample is uncompressed MVT bytes; b"" means: tile exists, nothing to deliver.
```

Multiple layers can be filtered in one call with `export_sample` and
`LayerFilter`:

```python
from pmtiles_sample import LayerFilter, export_sample

sample = export_sample(
    "city.pmtiles", 8, 138, 91,
    {
        "roads": LayerFilter("roads", "access", "private",
                             frozenset({"access", "kind"})),
        "poles": LayerFilter("poles", "status", "audit",
                             frozenset({"status"})),
    },
)
```

## Command line

```sh
python -m pmtiles_sample city.pmtiles 8 138 91 \
    --layer inspection --attr access --value private \
    --allow access --allow kind -o sample.mvt
```

Exit codes: `0` success, `2` coordinate not in archive, `3` invalid tile
content, `4` sample over the size budget, `5` usage error.

## Errors

| Exception | Meaning |
| --- | --- |
| `TileNotFoundError` | XYZ coordinate is not present in the archive. |
| `TileContentError` | Tile body is malformed; `.z/.x/.y` and `.part` locate the failure. |
| `OutputTooLargeError` | The filtered sample exceeds the delivery budget. |
| `ArchiveError` | The PMTiles archive header/directories are unsupported or malformed. |

## Tests

```sh
python3 -I tests/runner.py test_filtering test_errors test_archive test_cli test_memory
```

The optional large-envelope stress test (tens of seconds, near one million
features) is run separately:

```sh
TARGET_MIB=80 python3 -I tests/stress_memory.py
```
