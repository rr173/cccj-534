# Appending corrections to a PMTiles archive

`pmtiles.patch` combines a base PMTiles v3 archive with a smaller patch
archive under the control of a correction manifest, and writes a new archive
that ordinary PMTiles readers can use directly.

```python
from pmtiles.patch import apply_patch

result = apply_patch(
    "base.pmtiles",
    "patch.pmtiles",
    "corrections.json",
    "delivery.pmtiles",  # must not exist yet
)
```

The result is a dict with `applied` and `conflicts` lists, plus the delivered
`tile_count`, zoom range and section sizes.  A JSON report can be written by
the `bin/pmtiles-patch` command with `--report`.

## Manifest

The manifest is JSON (a dictionary, a delimited text file, or a list).  Each
entry names an XYZ coordinate, an action and the SHA-256 of the bytes stored
in the archive for that coordinate (tile data is hashed as stored, before any
reader-side decompression):

```json
[
  {"z": 0, "x": 0, "y": 0, "action": "replace", "expected_sha256": "..."},
  {"z": 1, "x": 1, "y": 1, "action": "remove",  "expected_sha256": "..."}
]
```

* `replace` requires a tile for the same coordinate in the patch archive.
  `expected_sha256` is the digest of the body currently expected in the base
  archive, or `null` (or `"expected_state": "missing"`) when the base archive
  is expected to have no tile at that coordinate (an addition).
* `remove` requires `expected_sha256` and forbids a tile at that coordinate in
  the patch archive.

Entries may appear in any order; each coordinate may appear only once.  Every
tile stored in the patch archive must correspond one-to-one to a `replace`
entry, and a `replace` entry must have its tile stored in the patch archive.

## Conflict handling

Before writing anything, the actual body of every affected base coordinate and
every patch body is compared with the manifest.  A coordinate whose actual
state does not match the expectation is recorded as a conflict (coordinate,
expectation, and the actual digest or `missing`) and keeps its base state.  The
remaining corrections are still applied.

Manifest/patch disagreements (a patch tile with no manifest entry, a replace
entry without a patch tile, a remove entry that has a patch tile, duplicate
coordinates) fail the whole run.

## Delivery

* The base archive's metadata and header fields (bounds, centre, tile type and
  tile compression) are preserved; zoom range and tile counts are recomputed
  from the delivered coordinates.  The result is uncompressed-clustered, so
  deduplicated bodies may point at earlier tile data offsets.
* Every coordinate appears at most once when traversing the result.
* A body shared by several coordinates in the base archive stays in place for
  coordinates that are not corrected; only the corrected coordinate gets the
  new body.
* An empty result is refused: at least one tile must remain.
* The output path is never created on failure; inputs are never modified.

## Validation and I/O

The inputs are read by range.  Directory sections, metadata and tile bodies
referenced by a directory are fetched; each stored body is fetched once and
hashed, so coordinates that share a body cost one read.  Bytes not referenced
by any directory are not fetched.  Bodies are spooled to a temporary file
rather than held in memory, keeping peak memory bounded.

Malformed archives are rejected with the input name and the region at fault:
bad magic, wrong version, truncated sections, truncated or corrupt directory
varints, references outside the declared sections, and duplicate records for a
coordinate.  Internal directory compression must be gzip.  A failed archive
does not prevent a later valid patch in the same process.
