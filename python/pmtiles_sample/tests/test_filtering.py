"""Tests for filtering, value-type preservation and re-serialisation."""

from __future__ import annotations

import os
import tempfile

from builders import (
    build_archive,
    feature,
    gzip_bytes,
    layer,
    tile,
    value_bool,
    value_double,
    value_float,
    value_int,
    value_sint,
    value_string,
    value_uint,
)
from decoder import decode_tile, feature_attributes
from pmtiles_sample import (
    LayerFilter,
    TileNotFoundError,
    export_layer_sample,
    export_sample,
)


def _write(blob: bytes) -> str:
    fd, path = tempfile.mkstemp(suffix=".pmtiles")
    with os.fdopen(fd, "wb") as fh:
        fh.write(blob)
    return path


# Two layers; the selected "roads" layer mixes matching and non-matching
# features and exercises every MVT value type.
def _rich_tile() -> bytes:
    keys = [
        "access",   # 0
        "kind",     # 1
        "lanes",    # 2 -> int
        "toll",     # 3 -> uint
        "delta",    # 4 -> sint
        "oneway",   # 5 -> bool
        "width",    # 6 -> float
        "score",    # 7 -> double
        "name",     # 8 -> string
    ]
    values = [
        value_string("private"),       # 0
        value_string("public"),        # 1
        value_string("service"),       # 2
        value_int(-7),                 # 3
        value_uint(4),                 # 4
        value_sint(-12345),            # 5
        value_bool(True),              # 6
        value_float(3.5),              # 7
        value_double(11.25),           # 8
        value_string("Via Roma"),      # 9
    ]
    # Feature 1001 references every MVT value type through a distinct key.
    f_match_a = feature(
        1001,
        [0, 0, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6, 7, 7, 8, 8, 9],
        2,
        [(1, 1, [(9, 8)]), (2, 2, [(1, 2), (3, 4)]), (7, 1, [])],
    )
    f_nomatch = feature(
        1002, [0, 1, 1, 2], 2,
        [(1, 1, [(1, 1)]), (2, 1, [(5, 5)]), (7, 1, [])],
    )
    f_match_b = feature(
        1003, [0, 0, 3, 4, 2, 3], 1,
        [(1, 1, [(20, 20)])],
    )
    roads = layer("roads", [f_match_a, f_nomatch, f_match_b], keys, values)
    other = layer(
        "buildings",
        [feature(2001, [0, 0], 3,
                 [(1, 1, [(0, 0)]), (2, 3, [(1, 0), (1, 1), (0, 1)]),
                  (7, 1, [])])],
        ["access"], [value_string("private")],
    )
    return tile(roads, other)


def test_filter_keeps_only_matching_features_and_order():
    path = _write(build_archive({(5, 10, 12): gzip_bytes(_rich_tile())}))
    try:
        out = export_layer_sample(
            path, 5, 10, 12, "roads", "access", "private",
            ("access", "kind", "lanes", "toll", "delta", "oneway",
             "width", "score", "name"),
        )
    finally:
        os.unlink(path)
    decoded = decode_tile(out)
    assert list(decoded) == ["roads"], "non-selected layer must be omitted"
    ids = [f["id"] for f in decoded["roads"]["features"]]
    assert ids == [1001, 1003], "relative feature order must be preserved"


def test_all_mvt_value_types_preserved():
    path = _write(build_archive({(5, 10, 12): gzip_bytes(_rich_tile())}))
    try:
        out = export_layer_sample(
            path, 5, 10, 12, "roads", "access", "private",
            ("access", "kind", "lanes", "toll", "delta", "oneway",
             "width", "score", "name"),
        )
    finally:
        os.unlink(path)
    layer_ = decode_tile(out)["roads"]
    attrs = feature_attributes(layer_, layer_["features"][0])
    assert attrs["access"] == ("string", "private")
    assert attrs["kind"] == ("string", "service")
    assert attrs["lanes"] == ("int", -7)
    assert attrs["toll"] == ("uint", 4)
    assert attrs["delta"] == ("sint", -12345)
    assert attrs["oneway"] == ("bool", True)
    assert attrs["width"] == ("float", 3.5)
    assert attrs["score"] == ("double", 11.25)
    assert attrs["name"] == ("string", "Via Roma")


def test_float_and_double_types_distinct():
    path = _write(build_archive({(5, 10, 12): gzip_bytes(_rich_tile())}))
    try:
        out = export_layer_sample(
            path, 5, 10, 12, "roads", "access", "private",
            ("access", "lanes", "toll", "delta", "oneway", "width", "score"),
        )
    finally:
        os.unlink(path)
    layer_ = decode_tile(out)["roads"]
    value_types = {t for t, _ in layer_["values"]}
    assert {"float", "double", "int", "uint", "sint", "bool",
            "string"} <= value_types


def test_filter_attribute_dropped_when_not_allowed():
    path = _write(build_archive({(5, 10, 12): gzip_bytes(_rich_tile())}))
    try:
        out = export_layer_sample(
            path, 5, 10, 12, "roads", "access", "private",
            ("kind",),  # 'access' used for filtering but not delivered
        )
    finally:
        os.unlink(path)
    layer_ = decode_tile(out)["roads"]
    assert "access" not in layer_["keys"]
    for feature in layer_["features"]:
        attrs = feature_attributes(layer_, feature)
        assert "access" not in attrs
    # Matching features still present, geometry and id intact.
    assert [f["id"] for f in layer_["features"]] == [1001, 1003]
    assert all(f["geometry"] for f in layer_["features"])


def test_no_match_returns_empty_but_valid_mvt():
    path = _write(build_archive({(5, 10, 12): gzip_bytes(_rich_tile())}))
    try:
        out = export_layer_sample(
            path, 5, 10, 12, "roads", "access", "restricted", ("access",)
        )
    finally:
        os.unlink(path)
    assert out == b"", "no deliverable feature yields a legal empty MVT"
    assert decode_tile(out) == {}


def test_missing_coordinate_distinct_from_empty():
    path = _write(build_archive({(5, 10, 12): gzip_bytes(_rich_tile())}))
    try:
        try:
            export_layer_sample(
                path, 5, 11, 12, "roads", "access", "private", ("access",)
            )
        except TileNotFoundError as exc:
            assert (exc.z, exc.x, exc.y) == (5, 11, 12)
        else:
            raise AssertionError("expected TileNotFoundError")
    finally:
        os.unlink(path)


def test_uncompressed_tile_body_supported():
    # tile_compression=1 (none) and the stored body is plain protobuf.
    path = _write(
        build_archive({(3, 2, 1): _rich_tile()}, tile_compression=1)
    )
    try:
        out = export_layer_sample(
            path, 3, 2, 1, "roads", "access", "private", ("access", "kind")
        )
    finally:
        os.unlink(path)
    decoded = decode_tile(out)
    assert [f["id"] for f in decoded["roads"]["features"]] == [1001, 1003]


def test_gzip_body_accepted_even_when_header_says_none():
    # Header claims no compression, but body is actually gzip (tolerant read).
    path = _write(
        build_archive({(3, 2, 1): gzip_bytes(_rich_tile())},
                      tile_compression=1)
    )
    try:
        out = export_layer_sample(
            path, 3, 2, 1, "roads", "access", "private", ("access",)
        )
    finally:
        os.unlink(path)
    assert decode_tile(out)["roads"]["features"]


def test_keys_values_after_features_supported():
    keys = ["access"]
    values = [value_string("yes"), value_string("no")]
    f1 = feature(7, [0, 0], 1, [(1, 1, [(1, 1)])])
    f2 = feature(8, [0, 1], 1, [(1, 1, [(2, 2)])])
    # Tables emitted after features, which is spec-legal.
    layer_msg = layer(
        "pts", [f1, f2], keys, values, order="trailing_tables"
    )
    path = _write(build_archive({(2, 1, 1): gzip_bytes(tile(layer_msg))}))
    try:
        out = export_layer_sample(
            path, 2, 1, 1, "pts", "access", "yes", ("access",)
        )
    finally:
        os.unlink(path)
    decoded = decode_tile(out)
    assert [f["id"] for f in decoded["pts"]["features"]] == [7]


def test_keys_values_only_referenced_by_delivered_features():
    path = _write(build_archive({(5, 10, 12): gzip_bytes(_rich_tile())}))
    try:
        out = export_layer_sample(
            path, 5, 10, 12, "roads", "access", "private",
            ("access", "kind"),
        )
    finally:
        os.unlink(path)
    layer_ = decode_tile(out)["roads"]
    # Only keys actually referenced by kept features survive.
    assert set(layer_["keys"]) <= {"access", "kind"}
    referenced = set()
    for feature in layer_["features"]:
        referenced.update(feature["tags"][0::2])
        referenced.update(feature["tags"][1::2])
    # Every key/value index used by a feature exists.
    for feature in layer_["features"]:
        for i in range(0, len(feature["tags"]), 2):
            assert feature["tags"][i] < len(layer_["keys"])
            assert feature["tags"][i + 1] < len(layer_["values"])
    # Values referenced only by the dropped public feature are gone.
    assert ("string", "public") not in layer_["values"]


def test_multi_layer_filter_map():
    path = _write(build_archive({(5, 10, 12): gzip_bytes(_rich_tile())}))
    try:
        filters = {
            "roads": LayerFilter(
                "roads", "access", "private", frozenset({"access"})
            ),
            "buildings": LayerFilter(
                "buildings", "access", "private", frozenset({"access"})
            ),
        }
        out = export_sample(path, 5, 10, 12, filters)
    finally:
        os.unlink(path)
    decoded = decode_tile(out)
    assert set(decoded) == {"roads", "buildings"}


def test_non_string_filter_value_does_not_match():
    # A numeric value under the filter key must never match a string query.
    keys = ["code"]
    values = [value_int(42), value_string("42")]
    f_num = feature(1, [0, 0], 1, [(1, 1, [(1, 1)])])
    f_str = feature(2, [0, 1], 1, [(1, 1, [(2, 2)])])
    layer_msg = layer("n", [f_num, f_str], keys, values)
    path = _write(build_archive({(1, 0, 0): gzip_bytes(tile(layer_msg))}))
    try:
        out = export_layer_sample(
            path, 1, 0, 0, "n", "code", "42", ("code",)
        )
    finally:
        os.unlink(path)
    decoded = decode_tile(out)
    assert [f["id"] for f in decoded["n"]["features"]] == [2]


def test_sample_over_budget_raises():
    from pmtiles_sample import OutputTooLargeError

    path = _write(build_archive({(5, 10, 12): gzip_bytes(_rich_tile())}))
    try:
        try:
            export_layer_sample(
                path, 5, 10, 12, "roads", "access", "private",
                ("access", "kind"),
                sample_budget=10,  # impossibly small
            )
        except OutputTooLargeError as exc:
            assert (exc.z, exc.x, exc.y) == (5, 10, 12)
            assert exc.budget == 10
        else:
            raise AssertionError("expected OutputTooLargeError")
    finally:
        os.unlink(path)


def test_filter_layer_absent_from_tile_returns_empty():
    # The tile only has a 'roads' layer; filtering an unrelated layer must
    # behave like "coordinate exists, nothing deliverable" (empty MVT).
    path = _write(build_archive({(5, 10, 12): gzip_bytes(_rich_tile())}))
    try:
        out = export_layer_sample(
            path, 5, 10, 12, "nonexistent", "access", "private",
            ("access",),
        )
    finally:
        os.unlink(path)
    assert out == b""
    assert decode_tile(out) == {}


def test_duplicate_layer_name_rejected():
    from pmtiles_sample import TileContentError

    keys = ["access"]
    values = [value_string("private")]
    f1 = feature(1, [0, 0], 1, [(1, 1, [(1, 1)])])
    layer_msg = layer("dup", [f1], keys, values)
    path = _write(build_archive({(1, 0, 0): gzip_bytes(tile(layer_msg, layer_msg))}))
    try:
        try:
            export_layer_sample(
                path, 1, 0, 0, "dup", "access", "private", ("access",)
            )
        except TileContentError as exc:
            assert "duplicate" in str(exc)
        else:
            raise AssertionError("expected TileContentError for duplicate layer")
    finally:
        os.unlink(path)


def test_geometry_spanning_multiple_64kib_blocks():
    # A single LineTo run long enough that the geometry payload crosses the
    # 64 KiB streaming block boundary, exercising cross-block varint handling.
    from builders import varint as enc_varint, zigzag, len_field

    keys = ["access"]
    values = [value_string("private")]
    # ~40k points, two varint bytes each on average -> > 64 KiB geometry.
    points = [((j * 3) & 0x7F, (j * 5) & 0x7F) for j in range(40_000)]
    geom = [(1, 1, [(0, 0)]), (2, 40_000, points)]
    big = feature(99, [0, 0], 2, geom)
    layer_msg = layer("long", [big], keys, values)
    tile_msg = tile(layer_msg)
    assert len(tile_msg) > 65536, "fixture must exceed one streaming block"

    # Independently compute the expected geometry payload bytes.
    expected_geom = bytearray()
    for command_id, count, pts in geom:
        expected_geom += enc_varint((count << 3) | command_id)
        for dx, dy in pts:
            expected_geom += enc_varint(zigzag(dx))
            expected_geom += enc_varint(zigzag(dy))
    expected_geom = bytes(expected_geom)
    assert len(expected_geom) > 65536

    path = _write(build_archive({(3, 1, 1): gzip_bytes(tile_msg)}))
    try:
        out = export_layer_sample(
            path, 3, 1, 1, "long", "access", "private", ("access",)
        )
    finally:
        os.unlink(path)
    decoded = decode_tile(out)
    feat = decoded["long"]["features"][0]
    assert feat["id"] == 99
    # Geometry bytes survive the block-spanning scan byte-for-byte.
    assert feat["geometry"] == expected_geom
