"""Exception hierarchy for pmtiles_sample.

All errors carry the XYZ coordinate of the tile being processed so that a
caller handling a batch export can pinpoint the failing sample.  Errors are
never retried internally and do not leave global state behind, so the same
process can export another tile after an exception.
"""

from __future__ import annotations


class SampleError(Exception):
    """Base class for every error raised by this package."""


class ArchiveError(SampleError):
    """The PMTiles v3 archive itself is malformed or unsupported."""


class TileNotFoundError(SampleError):
    """The requested XYZ coordinate is not present in the archive.

    This is distinct from a tile that exists but contains no deliverable
    features: the latter results in a legal, empty MVT (``b""``).
    """

    def __init__(self, z: int, x: int, y: int):
        self.z = z
        self.x = x
        self.y = y
        super().__init__(f"tile z={z} x={x} y={y} is not present in the archive")


class TileContentError(SampleError):
    """The stored tile body cannot be decoded into a legal MVT.

    The message always contains the coordinate (``z/x/y``) and the part of
    the message that failed (gzip body, protobuf boundary, tag index, ...).
    """

    def __init__(self, z: int, x: int, y: int, part: str, detail: str):
        self.z = z
        self.x = x
        self.y = y
        self.part = part
        super().__init__(
            f"tile z={z} x={x} y={y}: invalid content in {part}: {detail}"
        )


class OutputTooLargeError(SampleError):
    """The filtered sample itself exceeds the delivery size budget."""

    def __init__(self, z: int, x: int, y: int, size: int, budget: int):
        self.z = z
        self.x = x
        self.y = y
        self.size = size
        self.budget = budget
        super().__init__(
            f"tile z={z} x={x} y={y}: filtered sample is {size} bytes, "
            f"exceeding the {budget} byte delivery budget"
        )
