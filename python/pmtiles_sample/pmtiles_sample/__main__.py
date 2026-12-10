"""Command line entry point for pmtiles_sample.

Example
-------
python -m pmtiles_sample archive.pmtiles 8 138 91 \\
    --layer roads --attr access --value private \\
    --allow access --allow kind --allow road_class -o sample.mvt
"""

from __future__ import annotations

import argparse
import sys

from .errors import (
    ArchiveError,
    OutputTooLargeError,
    SampleError,
    TileContentError,
    TileNotFoundError,
)
from .exporter import DEFAULT_SAMPLE_BUDGET, export_layer_sample

# Exit codes distinguish the contract's failure classes.
EXIT_OK = 0
EXIT_NOT_FOUND = 2
EXIT_INVALID = 3
EXIT_TOO_LARGE = 4
EXIT_USAGE = 5


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pmtiles_sample",
        description=(
            "Export one XYZ tile from an unmodified PMTiles v3 archive as a "
            "filtered, uncompressed MVT v2 sample."
        ),
    )
    parser.add_argument("archive", help="path to the PMTiles v3 archive")
    parser.add_argument("z", type=int, help="tile zoom level")
    parser.add_argument("x", type=int, help="tile column (XYZ)")
    parser.add_argument("y", type=int, help="tile row (XYZ, top-left origin)")
    parser.add_argument("--layer", required=True, help="layer name to filter")
    parser.add_argument(
        "--attr", required=True,
        help="attribute name whose string value is matched exactly",
    )
    parser.add_argument(
        "--value", required=True,
        help="exact string value that selects deliverable features",
    )
    parser.add_argument(
        "--allow", action="append", default=[], metavar="FIELD",
        help="attribute name allowed in the output (repeatable); the filter "
        "attribute is only included when also listed here",
    )
    parser.add_argument(
        "-o", "--output",
        help="output file (default: stdout); empty tiles write zero bytes",
    )
    parser.add_argument(
        "--max-bytes", type=int, default=DEFAULT_SAMPLE_BUDGET,
        help=f"maximum sample size in bytes (default {DEFAULT_SAMPLE_BUDGET})",
    )
    return parser


def main(argv: "list[str] | None" = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        sample = export_layer_sample(
            args.archive, args.z, args.x, args.y,
            layer=args.layer,
            attribute=args.attr,
            value=args.value,
            allowed_attributes=tuple(args.allow),
            sample_budget=args.max_bytes,
        )
    except TileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_NOT_FOUND
    except OutputTooLargeError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_TOO_LARGE
    except (TileContentError, ArchiveError) as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_INVALID
    except SampleError as exc:  # pragma: no cover - safety net
        print(str(exc), file=sys.stderr)
        return EXIT_INVALID

    if args.output:
        with open(args.output, "wb") as fh:
            fh.write(sample)
    else:
        sys.stdout.buffer.write(sample)
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
