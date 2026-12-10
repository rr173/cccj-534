"""Tests for strict whole-tile validation and error reporting.

Every corrupt input must raise TileContentError naming the coordinate and
the failing part, must not return partial output, and a subsequent export of
a healthy tile in the same process must still succeed.
"""

from __future__ import annotations

import gzip
import os
import tempfile

from builders import (
    build_archive,
    feature,
    gzip_bytes,
    layer,
    tile,
    value_string,
    varint,
)
from pmtiles_sample import (
    TileContentError,
    export_layer_sample,
)

COORD = (5, 10, 12)


def _write(blob: bytes) -> str:
    fd, path = tempfile.mkstemp(suffix=".pmtiles")
    with os.fdopen(fd, "wb") as fh:
        fh.write(blob)
    return path


def _good_tile() -> bytes:
    keys = ["access"]
    values = [value_string("private"), value_string("public")]
    f1 = feature(1, [0, 0], 1, [(1, 1, [(1, 1)])])
    f2 = feature(2, [0, 1], 1, [(1, 1, [(2, 2)])])
    return tile(layer("roads", [f1, f2], keys, values))


def _expect_error(blob: bytes, part_fragment: str) -> TileContentError:
    path = _write(build_archive({COORD: blob}))
    try:
        try:
            export_layer_sample(
                path, *COORD, "roads", "access", "private", ("access",)
            )
        except TileContentError as exc:
            assert (exc.z, exc.x, exc.y) == COORD, "error must name coordinate"
            assert part_fragment in str(exc), (
                f"expected {part_fragment!r} in {exc!s}"
            )
            return exc
        raise AssertionError("expected TileContentError")
    finally:
        os.unlink(path)


def test_truncated_gzip_body_rejected_with_coordinate():
    full = gzip_bytes(_good_tile())
    # Cut the gzip member well before its trailer.
    truncated = full[: len(full) // 2]
    _expect_error(truncated, "gzip")


def test_corrupt_gzip_crc_rejected():
    full = bytearray(gzip_bytes(_good_tile()))
    full[-5] ^= 0xFF  # corrupt the CRC32 trailer
    _expect_error(bytes(full), "gzip")


def test_trailing_bytes_after_gzip_member_rejected():
    full = gzip_bytes(_good_tile()) + b"\x00\x01\x02"
    _expect_error(full, "gzip")


def test_mvt_field_truncated_inside_message():
    # A layer whose declared length runs past the actual tile bytes.
    good = _good_tile()
    # Walk to the layer length and inflate it beyond the payload.
    # Simpler: append a layer header with an impossible inner length.
    bogus = good + b"\x1a" + varint(9999) + b"\x0a\x03abc"
    _expect_error(gzip_bytes(bogus), "vector tile")


def test_feature_key_index_out_of_range():
    keys = ["access"]
    values = [value_string("private")]
    # Tag references key index 7, but the layer has only one key.
    bad = feature(1, [7, 0], 1, [(1, 1, [(1, 1)])])
    blob = gzip_bytes(tile(layer("roads", [bad], keys, values)))
    _expect_error(blob, "tags")


def test_feature_value_index_out_of_range():
    keys = ["access"]
    values = [value_string("private")]
    # Tag references value index 9, but the layer has only one value.
    bad = feature(1, [0, 9], 1, [(1, 1, [(1, 1)])])
    blob = gzip_bytes(tile(layer("roads", [bad], keys, values)))
    _expect_error(blob, "tags")


def test_odd_tag_count_cannot_form_pairs():
    keys = ["access"]
    values = [value_string("private")]
    bad = feature(1, [0], 1, [(1, 1, [(1, 1)])])
    blob = gzip_bytes(tile(layer("roads", [bad], keys, values)))
    _expect_error(blob, "tags")


def test_feature_without_geometry_rejected():
    # Hand-build a feature containing only an id (field 1).
    feat_body = varint((1 << 3) | 0) + varint(42)
    layer_body = (
        b"\x0a\x05roads"
        + b"\x12" + varint(len(feat_body)) + feat_body
        + b"\x78\x02"  # version = 2
        + b"\x80\x20\x00\x20"  # extent 4096 (field 16)
    )
    # rebuild extent cleanly
    from builders import varint_field, len_field
    layer_body = (
        len_field(1, b"roads")
        + len_field(2, feat_body)
        + varint_field(15, 2)
        + varint_field(16, 4096)
    )
    tile_msg = len_field(3, layer_body)
    _expect_error(gzip_bytes(tile_msg), "geometry")


def test_illegal_geometry_command_rejected():
    keys = ["access"]
    values = [value_string("private")]
    # Command id 5 is not legal; build geometry manually.
    geom = varint((1 << 3) | 5)  # count=1, id=5
    feat_body = (
        varint((1 << 3) | 0) + varint(1)
        + varint((3 << 3) | 0) + varint(1)
        + varint((4 << 3) | 2) + varint(len(geom)) + geom
    )
    from builders import len_field, varint_field
    layer_body = (
        len_field(1, b"roads")
        + len_field(2, feat_body)
        + len_field(3, b"access")
        + len_field(4, values[0])
        + varint_field(15, 2)
        + varint_field(16, 4096)
    )
    _expect_error(gzip_bytes(len_field(3, layer_body)), "geometry")


def test_unknown_wire_type_rejected():
    # Field 3 (layer) with the reserved wire type 6.
    bogus = varint((3 << 3) | 6)
    _expect_error(gzip_bytes(bogus), "vector tile")


def test_validation_covers_filtered_out_layer():
    # A corrupt non-selected layer must still fail the whole export.
    good_roads = layer(
        "roads",
        [feature(1, [0, 0], 1, [(1, 1, [(1, 1)])])],
        ["access"], [value_string("private")],
    )
    bad_layer_body = b"\x0a\x03bad" + b"\x12" + varint(50) + b"\x00"
    from builders import len_field
    bad = len_field(3, bad_layer_body)
    _expect_error(gzip_bytes(tile(good_roads, bad)), "layer")


def test_validation_covers_filtered_out_feature():
    # The selected layer contains a valid match and a corrupt feature.
    keys = ["access"]
    values = [value_string("private")]
    good = feature(1, [0, 0], 1, [(1, 1, [(1, 1)])])
    # Corrupt feature: value index out of range.
    bad = feature(2, [0, 5], 1, [(1, 1, [(2, 2)])])
    blob = gzip_bytes(tile(layer("roads", [good, bad], keys, values)))
    _expect_error(blob, "tags")


def test_error_does_not_poison_later_exports():
    bad_path = _write(
        build_archive({COORD: gzip_bytes(_good_tile())[: 20]})
    )
    good_blob = gzip_bytes(_good_tile())
    good_path = _write(build_archive({COORD: good_blob}))
    try:
        try:
            export_layer_sample(
                bad_path, *COORD, "roads", "access", "private", ("access",)
            )
            raise AssertionError("expected failure on truncated tile")
        except TileContentError:
            pass
        # Same process, healthy archive must still export cleanly.
        out = export_layer_sample(
            good_path, *COORD, "roads", "access", "private", ("access",)
        )
        assert out
    finally:
        os.unlink(bad_path)
        os.unlink(good_path)


def test_uncompressed_truncated_body_rejected():
    good = _good_tile()
    # Stored uncompressed but cut short; header says compression=none.
    path = _write(
        build_archive({COORD: good[: len(good) - 3]}, tile_compression=1)
    )
    try:
        try:
            export_layer_sample(
                path, *COORD, "roads", "access", "private", ("access",)
            )
        except TileContentError as exc:
            assert (exc.z, exc.x, exc.y) == COORD
        else:
            raise AssertionError("expected TileContentError")
    finally:
        os.unlink(path)
