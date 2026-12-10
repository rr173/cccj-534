"""Public entry point: export a filtered MVT v2 sample from a PMTiles v3
archive without modifying the archive.
"""

from __future__ import annotations

import os
from typing import BinaryIO, Mapping, Union

from .archive import PMTilesArchive
from .errors import ArchiveError
from .mvt import LayerFilter, pass1_validate, pass2_render

PathOrFile = Union[str, bytes, os.PathLike, BinaryIO]

# Delivery budget for one rendered sample (spec requirement for this tool).
DEFAULT_SAMPLE_BUDGET = 1 << 20  # 1 MiB


def _make_source(target: PathOrFile):
    """Return a ``(source_callable, closer)`` pair for a path or file object."""
    if hasattr(target, "read"):
        if not target.seekable():
            raise ArchiveError("archive file object must be seekable")

        def source(offset: int, length: int) -> bytes:
            target.seek(offset)
            blob = target.read(length)
            return blob

        return source, lambda: None

    path = os.fspath(target)
    fh = open(path, "rb")

    def source(offset: int, length: int) -> bytes:
        fh.seek(offset)
        return fh.read(length)

    return source, fh.close


def _build_scans(filters: Mapping[str, LayerFilter]) -> dict:
    scans: dict[str, object] = {}
    for layer_name, rule in filters.items():
        if not isinstance(rule, LayerFilter):
            raise TypeError(
                f"filter for layer {layer_name!r} must be a LayerFilter"
            )
        if rule.layer != layer_name:
            raise ValueError(
                f"filter layer name {rule.layer!r} does not match its key "
                f"{layer_name!r}"
            )
        from .mvt import _LayerScan
        scans[layer_name] = _LayerScan(name=layer_name, rule=rule)
    return scans


def export_sample(
    archive: PathOrFile,
    z: int,
    x: int,
    y: int,
    filters: Mapping[str, LayerFilter],
    *,
    sample_budget: int = DEFAULT_SAMPLE_BUDGET,
) -> bytes:
    """Export one XYZ tile as an uncompressed, attribute-filtered MVT v2.

    Parameters
    ----------
    archive:
        Path to a PMTiles v3 file, or an open seekable binary file object.
    z, x, y:
        XYZ tile coordinate.
    filters:
        Mapping of layer name to :class:`LayerFilter`.  Layers without a
        filter are never delivered.  A filtered layer with no matching
        feature is omitted from the output.
    sample_budget:
        Maximum rendered sample size in bytes (default 1 MiB).

    Returns
    -------
    bytes
        Uncompressed MVT bytes readable by any standard MVT reader.
        ``b""`` is a legal empty tile meaning "coordinate exists, but no
        deliverable feature"; a missing coordinate raises
        :class:`TileNotFoundError` instead.
    """
    if not filters:
        raise ValueError("at least one LayerFilter is required")
    source, closer = _make_source(archive)
    try:
        pm = PMTilesArchive(source)
        offset, length, compression = pm.locate(z, x, y)
        coord = (z, x, y)
        scans = _build_scans(filters)
        order = pass1_validate(
            source, offset, length, compression, coord, scans
        )
        return pass2_render(
            source, offset, length, compression, coord,
            scans, order, sample_budget,
        )
    finally:
        closer()


def export_layer_sample(
    archive: PathOrFile,
    z: int,
    x: int,
    y: int,
    layer: str,
    attribute: str,
    value: str,
    allowed_attributes: "set[str] | frozenset[str] | tuple[str, ...]",
    *,
    sample_budget: int = DEFAULT_SAMPLE_BUDGET,
) -> bytes:
    """Convenience wrapper for the single-layer case from the task brief."""
    rule = LayerFilter(
        layer=layer,
        attribute=attribute,
        value=value,
        allowed_attributes=frozenset(allowed_attributes),
    )
    return export_sample(
        archive, z, x, y, {layer: rule}, sample_budget=sample_budget
    )


__all__ = [
    "LayerFilter",
    "export_sample",
    "export_layer_sample",
    "DEFAULT_SAMPLE_BUDGET",
    "ArchiveError",
    "SampleError",
    "TileContentError",
    "TileNotFoundError",
    "OutputTooLargeError",
]
