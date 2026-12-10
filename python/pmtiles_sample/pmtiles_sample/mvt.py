"""MVT v2 streaming validation, attribute filtering and re-serialisation.

The tile is scanned twice, both times as a stream, so the decompressed
payload is never held in memory:

* pass 1 walks every layer and feature, validating the whole tile and
  recording which features of the selected layers match the filter;
* pass 2 re-reads the tile and streams the filtered output.  Only the raw
  bytes of features that survive the filter are buffered; by definition
  those features must fit inside the delivery size budget, so the working
  set stays small even on a 96 MiB decompressed source tile.
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass, field
from io import BytesIO
from typing import Optional

from .errors import OutputTooLargeError, TileContentError
from .wire import (
    GzipReader,
    RangeReader,
    SubMessage,
    iter_fields,
    read_len_value,
    read_varint,
    skip_field,
)

# MVT proto field numbers (vector_tile.proto).
T_LAYERS = 3
L_NAME = 1
L_FEATURES = 2
L_KEYS = 3
L_VALUES = 4
L_VERSION = 15
L_EXTENT = 16
F_ID = 1
F_TAGS = 2
F_TYPE = 3
F_GEOMETRY = 4
# Value oneof fields.
V_STRING = 1
V_FLOAT = 2
V_DOUBLE = 3
V_INT = 4
V_UINT = 5
V_SINT = 6
V_BOOL = 7

_GZIP_MAGIC = b"\x1f\x8b"
_UNBOUNDED = -1


@dataclass(frozen=True, slots=True)
class LayerFilter:
    """Delivery rule for one named layer.

    A feature is delivered only when it lives in ``layer``, carries the key
    ``attribute`` with a *string* value exactly equal to ``value``.  Only
    attribute names in ``allowed_attributes`` are written to the sample; the
    filter attribute itself is dropped unless it is also allowed.
    """

    layer: str
    attribute: str
    value: str
    allowed_attributes: frozenset[str]


@dataclass(slots=True)
class _LayerScan:
    """Pass-1 bookkeeping for a selected layer (compact, bounded storage)."""

    name: str
    rule: LayerFilter
    # Index of the filter attribute within the source layer's key table.
    filter_key_index: int = -1
    # For every source value index, its decoded string when the MVT value is
    # a string that could equal the query (same byte length); every other
    # MVT value type, or a different-length string, is stored as None.
    value_strings: list[Optional[str]] = field(default_factory=list)
    # All feature tag indices for the layer, packed into one 32-bit typed
    # array (4 bytes/tag). Layer-local key/value indices never need 64 bits.
    all_tags: "array[int]" = field(default_factory=lambda: array("I"))
    # Number of tag entries belonging to each feature (4 bytes/feature),
    # letting us walk the packed tags without a separate offset array.
    feature_tag_counts: "array[int]" = field(default_factory=lambda: array("I"))
    # One byte per feature in source order: 1 = delivered, 0 = filtered out.
    feature_matches: bytearray = field(default_factory=bytearray)
    kept_count: int = 0
    version: int = 1
    extent: int = 4096
    seen: bool = False

    def release_tag_buffer(self) -> None:
        """Free the packed tags once the match bitmap is computed."""
        self.all_tags = array("I")
        self.feature_tag_counts = array("I")


def _fail(coord: tuple[int, int, int], path: str, detail: str) -> TileContentError:
    z, x, y = coord
    return TileContentError(z, x, y, path, detail)


# --------------------------------------------------------------------------- #
# Value decoding
# --------------------------------------------------------------------------- #

def _decode_string_value(
    reader: SubMessage, coord: tuple[int, int, int], path: str
) -> Optional[str]:
    """Return the string value of an MVT Value, or None for other types.

    The whole sub-message is structurally validated regardless of type.
    """
    found = False
    string_value: Optional[str] = None
    for field_no, wire in iter_fields(reader):
        if field_no == V_STRING:
            if wire != 2:
                raise reader.fail("Value.string_value must be length-delimited")
            raw = read_len_value(reader)
            try:
                string_value = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _fail(
                    coord, path, f"string_value is not valid UTF-8: {exc}"
                ) from exc
            found = True
        elif field_no == V_FLOAT:
            if wire != 5:
                raise reader.fail("Value.float_value must be fixed32")
            reader.skip(4)
            found = True
        elif field_no == V_DOUBLE:
            if wire != 1:
                raise reader.fail("Value.double_value must be fixed64")
            reader.skip(8)
            found = True
        elif field_no in (V_INT, V_UINT, V_SINT, V_BOOL):
            if wire != 0:
                raise reader.fail(f"Value field {field_no} must be a varint")
            read_varint(reader)
            found = True
        else:
            skip_field(reader, wire)
    reader.assert_consumed()
    if not found:
        raise _fail(coord, path, "Value message contains no value field")
    return string_value


# --------------------------------------------------------------------------- #
# Feature / geometry validation (pass 1)
# --------------------------------------------------------------------------- #

def _count_varint_bytes(view: memoryview, start: int) -> int:
    """Return the length of the varint beginning at ``view[start]``.

    Returns 0 if the varint is not fully contained in this block, so the
    caller can carry the tail into the next block.  Rejects protobuf-style
    overlong/64-bit-overflowing encodings only when fully visible.
    """
    length = len(view)
    for i in range(start, min(start + 10, length)):
        if not (view[i] & 0x80):
            return i - start + 1
    return 0


def _block_varint_int(view: memoryview, start: int, size: int) -> int:
    result = 0
    for j in range(size):
        result |= (view[start + j] & 0x7F) << (7 * j)
    return result


def _validate_geometry(
    parent: SubMessage, coord: tuple[int, int, int], path: str
) -> None:
    """Validate a packed geometry command stream using zero-copy blocks.

    Coordinate varints dominate the byte/varint count.  They are scanned
    over memoryviews without materialising Python integers, so resident
    memory stays independent of the total number of coordinates.  Only
    command headers and (rarely) block-boundary varints become ints.
    """
    length = read_varint(parent)
    geom = SubMessage(parent, length, coord, path)

    pending = bytearray()       # bytes of a varint split across blocks
    params_remaining = 0        # zigzag coordinate varints still expected
    while not geom.eof or pending:
        block = geom.next_block()
        if not block:
            if pending:
                raise geom.fail("geometry varint truncated at block end")
            break
        index = 0
        block_len = len(block)
        while index < block_len:
            if pending:
                # Finish a varint that started in the previous block.
                need = 0
                for k in range(index, min(index + 10, block_len)):
                    if not (block[k] & 0x80):
                        need = k - index + 1
                        break
                if need == 0:
                    # Copies the bytes, so they survive the next block pull.
                    pending.extend(block[index:])
                    index = block_len
                    continue
                joined = bytes(pending) + bytes(block[index:index + need])
                index += need
                pending.clear()
                if params_remaining:
                    params_remaining -= 1
                    continue
                command_int = _block_varint_int(
                    memoryview(joined), 0, len(joined)
                )
                params_remaining = _apply_command(geom, command_int)
                continue

            size = _count_varint_bytes(block, index)
            if size == 0:
                # Varint continues in the next block; remember its prefix.
                pending.extend(block[index:])
                index = block_len
                break
            if params_remaining:
                # A coordinate parameter: validate encoding only, no int.
                params_remaining -= 1
                index += size
                continue

            command_int = _block_varint_int(block, index, size)
            index += size
            params_remaining = _apply_command(geom, command_int)
    geom.assert_consumed()
    if params_remaining:
        raise geom.fail("geometry ended while coordinate parameters remain")


def _apply_command(geom: SubMessage, command_int: int) -> int:
    """Validate one command header; return the number of following params."""
    command_id = command_int & 0x7
    command_count = command_int >> 3
    if command_id not in (1, 2, 7):
        raise geom.fail(
            f"unknown geometry command id {command_id} "
            "(only MoveTo=1, LineTo=2, ClosePath=7 are legal)"
        )
    if command_id == 7:
        if command_count != 1:
            raise geom.fail("ClosePath command count must be 1")
        return 0
    if command_count == 0:
        raise geom.fail(
            f"command id {command_id} has a zero command count"
        )
    # MoveTo/LineTo repeats each carry two zigzag coordinate varints.
    return command_count * 2


def _validate_feature(
    parent: SubMessage,
    coord: tuple[int, int, int],
    path: str,
    tag_sink: Optional["array[int]"] = None,
    tag_count_sink: Optional["array[int]"] = None,
) -> None:
    """Validate one feature structurally.

    When the layer is selected, tag indices are appended to ``tag_sink`` and
    the feature's tag count to ``tag_count_sink``.  Index range checks are
    deferred to the end of the layer because the MVT spec allows a layer's
    key/value tables to follow its features.
    """
    tag_count = 0
    has_geometry = False
    feature_type: Optional[int] = None
    for field_no, wire in iter_fields(parent):
        if field_no == F_ID:
            if wire != 0:
                raise parent.fail("feature id must be a varint")
            read_varint(parent)
        elif field_no == F_TAGS:
            if wire != 2:
                raise parent.fail("feature tags must be packed length-delimited")
            seg_len = read_varint(parent)
            seg = SubMessage(parent, seg_len, coord, f"{path}.tags")
            while not seg.eof:
                index = read_varint(seg)
                if tag_sink is not None:
                    tag_sink.append(index)
                tag_count += 1
            seg.assert_consumed()
            if tag_count % 2:
                raise _fail(
                    coord, f"{path}.tags",
                    f"odd number of tag entries ({tag_count}); keys and "
                    "values must alternate as pairs",
                )
        elif field_no == F_TYPE:
            if wire != 0:
                raise parent.fail("feature type must be a varint")
            feature_type = read_varint(parent)
            if feature_type not in (1, 2, 3):
                raise parent.fail(
                    f"feature geom_type {feature_type} is outside "
                    "POINT/LINESTRING/POLYGON (1..3)"
                )
        elif field_no == F_GEOMETRY:
            if wire != 2:
                raise parent.fail("feature geometry must be length-delimited")
            _validate_geometry(parent, coord, f"{path}.geometry")
            has_geometry = True
        else:
            skip_field(parent, wire)
    parent.assert_consumed()

    if not has_geometry:
        raise _fail(coord, path, "feature has no geometry field")
    if tag_count_sink is not None:
        tag_count_sink.append(tag_count)


# --------------------------------------------------------------------------- #
# Layer validation (pass 1)
# --------------------------------------------------------------------------- #

def _finalize_layer(
    scan: Optional[_LayerScan],
    key_count: int,
    value_count: int,
    coord: tuple[int, int, int],
    name: str,
) -> None:
    """Validate packed tag indices against the tables, then compute matches."""
    if scan is None:
        return
    tags = scan.all_tags
    counts = scan.feature_tag_counts
    # Range-check every key/value index once, in a single linear pass.
    for position, index in enumerate(tags):
        if position % 2 == 0 and index >= key_count:
            raise _fail(
                coord, f"layer {name!r}.tags",
                f"key index {index} out of range (layer has "
                f"{key_count} key(s); keys may appear after features)",
            )
        if position % 2 == 1 and index >= value_count:
            raise _fail(
                coord, f"layer {name!r}.tags",
                f"value index {index} out of range (layer has "
                f"{value_count} value(s); values may appear after features)",
            )
    target = scan.rule.value
    strings = scan.value_strings
    cursor = 0
    for tag_count in counts:
        end = cursor + tag_count
        matched = False
        if scan.filter_key_index >= 0:
            for i in range(cursor, end, 2):
                if tags[i] == scan.filter_key_index:
                    candidate = strings[tags[i + 1]]
                    if candidate is not None and candidate == target:
                        matched = True
                        break
        scan.feature_matches.append(1 if matched else 0)
        scan.kept_count += int(matched)
        cursor = end
    # Tags are no longer needed; pass 2 re-reads them from the archive.
    scan.release_tag_buffer()


def _scan_layer(
    tile_reader: SubMessage,
    length: int,
    coord: tuple[int, int, int],
    scans: dict[str, _LayerScan],
) -> str:
    layer = SubMessage(tile_reader, length, coord, "layer")
    name: Optional[str] = None
    key_count = 0
    value_count = 0
    scan: Optional[_LayerScan] = None
    feature_ordinal = 0
    query_len = 0
    for field_no, wire in iter_fields(layer):
        if field_no == L_NAME:
            if wire != 2:
                raise layer.fail("layer name must be length-delimited")
            raw = read_len_value(layer)
            try:
                name = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _fail(
                    coord, "layer.name", f"layer name is not UTF-8: {exc}"
                ) from exc
            scan = scans.get(name)
            if scan is not None:
                if scan.seen:
                    raise _fail(coord, f"layer {name!r}", "duplicate layer name")
                scan.seen = True
                query_len = len(scan.rule.value.encode("utf-8"))
        elif field_no == L_FEATURES:
            if wire != 2:
                raise layer.fail("layer features must be length-delimited")
            flen = read_varint(layer)
            path = (
                f"layer {name!r}.feature[{feature_ordinal}]"
                if name is not None
                else f"feature[{feature_ordinal}]"
            )
            feature = SubMessage(layer, flen, coord, path)
            if scan is not None:
                _validate_feature(
                    feature, coord, path,
                    scan.all_tags, scan.feature_tag_counts,
                )
            else:
                _validate_feature(feature, coord, path)
            feature_ordinal += 1
        elif field_no == L_KEYS:
            if wire != 2:
                raise layer.fail("layer keys must be length-delimited")
            raw = read_len_value(layer)
            try:
                key_name = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _fail(
                    coord, f"layer {name!r}.keys",
                    f"key is not valid UTF-8: {exc}",
                ) from exc
            if scan is not None and key_name == scan.rule.attribute:
                scan.filter_key_index = key_count
            key_count += 1
        elif field_no == L_VALUES:
            if wire != 2:
                raise layer.fail("layer values must be length-delimited")
            vlen = read_varint(layer)
            value_msg = SubMessage(
                layer, vlen, coord,
                f"layer {name!r}.value[{value_count}]",
            )
            text = _decode_string_value(
                value_msg, coord, f"layer {name!r}.value[{value_count}]"
            )
            if scan is not None:
                # Only strings that could equal the query are worth keeping;
                # everything else is represented cheaply by None.
                if text is not None and len(text.encode("utf-8")) == query_len:
                    scan.value_strings.append(text)
                else:
                    scan.value_strings.append(None)
            value_count += 1
        elif field_no == L_VERSION:
            if wire != 0:
                raise layer.fail("layer version must be a varint")
            version = read_varint(layer)
            if scan is not None:
                scan.version = version
        elif field_no == L_EXTENT:
            if wire != 0:
                raise layer.fail("layer extent must be a varint")
            extent = read_varint(layer)
            if scan is not None:
                scan.extent = extent
        else:
            skip_field(layer, wire)
    layer.assert_consumed()
    if name is None:
        raise _fail(coord, "layer", "layer has no name field")
    _finalize_layer(scan, key_count, value_count, coord, name)
    return name


def _open_tile_reader(
    source, offset: int, length: int, compression: int,
    coord: tuple[int, int, int],
):
    if compression == 2:  # gzip per archive header
        return GzipReader(source, offset, length, coord), True
    if compression == 1:  # header says uncompressed; tolerate gzip anyway
        if source(offset, 2) == _GZIP_MAGIC:
            return GzipReader(source, offset, length, coord), True
        return RangeReader(source, offset, length, coord, "tile body"), False
    raise _fail(  # pragma: no cover - archive layer rejects this earlier
        coord, "tile body", f"unsupported tile compression {compression}"
    )


def _walk_tile(reader, is_gzip: bool, coord, layer_callback):
    try:
        # For gzip, reader.remaining is the ISIZE-declared inflated length;
        # for an uncompressed tile it is the exact byte range length.
        tile = SubMessage(reader, reader.remaining, coord, "vector tile")
        for field_no, wire in iter_fields(tile):
            if field_no == T_LAYERS:
                if wire != 2:
                    raise tile.fail("tile layers must be length-delimited")
                llen = read_varint(tile)
                layer_callback(tile, llen)
            else:
                skip_field(tile, wire)
        tile.assert_consumed()
        if is_gzip:
            reader.finish()
    except EOFError as exc:
        raise _fail(
            coord, "vector tile", f"truncated protobuf message: {exc}"
        ) from exc


def pass1_validate(
    source, offset: int, length: int, compression: int,
    coord: tuple[int, int, int], scans: dict[str, _LayerScan],
) -> list[str]:
    """Validate every byte of the tile; return layer names in tile order."""
    reader, is_gzip = _open_tile_reader(source, offset, length, compression, coord)
    order: list[str] = []

    def callback(tile_reader, llen):
        order.append(_scan_layer(tile_reader, llen, coord, scans))

    _walk_tile(reader, is_gzip, coord, callback)
    return order


# --------------------------------------------------------------------------- #
# Pass 2: re-read the tile and serialise the filtered output
# --------------------------------------------------------------------------- #

def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _tag(field_no: int, wire: int) -> bytes:
    return _encode_varint((field_no << 3) | wire)


def _len_field(field_no: int, payload: bytes) -> bytes:
    return _tag(field_no, 2) + _encode_varint(len(payload)) + payload


def _rewrite_feature(
    raw_feature: bytes,
    coord: tuple[int, int, int],
    path: str,
    key_remap: dict[int, int],
    value_remap: dict[int, int],
) -> bytes:
    """Re-serialise one buffered feature with remapped tag indices.

    ID, type and geometry payloads are copied byte-for-byte, preserving the
    original feature ID and geometry encoding exactly.
    """
    src = RangeReader(
        lambda off, n, raw=raw_feature: raw[off:off + n],
        0, len(raw_feature), coord, path,
    )
    feature = SubMessage(src, len(raw_feature), coord, path)
    out = BytesIO()
    has_geometry = False
    for field_no, wire in iter_fields(feature):
        if field_no == F_ID:
            if wire != 0:
                raise feature.fail("feature id must be a varint")
            out.write(_tag(F_ID, 0))
            out.write(_encode_varint(read_varint(feature)))
        elif field_no == F_TAGS:
            if wire != 2:
                raise feature.fail("feature tags must be length-delimited")
            seg_len = read_varint(feature)
            seg = SubMessage(feature, seg_len, coord, f"{path}.tags")
            tags = []
            while not seg.eof:
                tags.append(read_varint(seg))
            seg.assert_consumed()
            new_tags = []
            for i in range(0, len(tags), 2):
                old_key, old_val = tags[i], tags[i + 1]
                if old_key in key_remap and old_val in value_remap:
                    new_tags.append(key_remap[old_key])
                    new_tags.append(value_remap[old_val])
            if new_tags:
                packed = b"".join(_encode_varint(t) for t in new_tags)
                out.write(_len_field(F_TAGS, packed))
        elif field_no == F_TYPE:
            if wire != 0:
                raise feature.fail("feature type must be a varint")
            out.write(_tag(F_TYPE, 0))
            out.write(_encode_varint(read_varint(feature)))
        elif field_no == F_GEOMETRY:
            if wire != 2:
                raise feature.fail("feature geometry must be length-delimited")
            glen = read_varint(feature)
            geometry = feature.read_exact(glen)
            out.write(_len_field(F_GEOMETRY, geometry))
            has_geometry = True
        else:
            skip_field(feature, wire)
    feature.assert_consumed()
    if not has_geometry:
        raise _fail(coord, path, "feature has no geometry field")
    return _len_field(L_FEATURES, out.getvalue())


def _pass2_layer(
    tile_reader: SubMessage,
    length: int,
    coord: tuple[int, int, int],
    scan: _LayerScan,
    budget: int,
) -> Optional[bytes]:
    """Stream one selected layer and return its filtered wire bytes.

    Returns ``None`` when the layer contributes no delivered features.
    """
    layer = SubMessage(tile_reader, length, coord, f"layer {scan.name!r}")
    rule = scan.rule
    allowed = rule.allowed_attributes

    # Dense source tables: index -> name (None if not deliverable) / raw
    # Value payload.
    key_names: list[Optional[str]] = []
    value_payloads: list[bytes] = []
    # Raw bytes of kept features (bounded by the delivery budget).
    kept_features: list[bytes] = []
    feature_ordinal = 0

    for field_no, wire in iter_fields(layer):
        if field_no == L_NAME:
            read_len_value(layer)
        elif field_no == L_FEATURES:
            flen = read_varint(layer)
            keep = (
                feature_ordinal < len(scan.feature_matches)
                and scan.feature_matches[feature_ordinal] == 1
            )
            feature_ordinal += 1
            if keep:
                # Only delivered features are ever buffered; the total is
                # bounded by the delivery size budget.
                kept_features.append(layer.read_exact(flen))
            else:
                # Drain discarded features without materialising their bytes.
                layer.skip(flen)
        elif field_no == L_KEYS:
            raw = read_len_value(layer)
            try:
                name = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _fail(
                    coord, f"layer {scan.name!r}.keys",
                    f"key is not valid UTF-8: {exc}",
                ) from exc
            key_names.append(name if name in allowed else None)
        elif field_no == L_VALUES:
            vlen = read_varint(layer)
            value_payloads.append(layer.read_exact(vlen))
        elif field_no in (L_VERSION, L_EXTENT):
            read_varint(layer)
        else:
            skip_field(layer, wire)
    layer.assert_consumed()

    if not kept_features:
        return None

    # First pass over the buffered features: determine the exact set of
    # (allowed key, value) pairs that delivered features reference.
    referenced_key_indices: set[int] = set()
    referenced_value_indices: set[int] = set()
    for raw in kept_features:
        rk, rv = _scan_buffered_feature_tags(
            raw, coord, scan, key_names, value_payloads
        )
        referenced_key_indices.update(rk)
        referenced_value_indices.update(rv)

    # Dense output indices in source-table order (deterministic, spec-legal).
    ordered_keys = sorted(
        i for i in referenced_key_indices if key_names[i] is not None
    )
    key_remap = {old: new for new, old in enumerate(ordered_keys)}
    ordered_values = sorted(referenced_value_indices)
    value_remap: dict[int, int] = {}
    dedup: dict[bytes, int] = {}
    output_values: list[bytes] = []
    for old in ordered_values:
        payload = value_payloads[old]
        if payload in dedup:
            value_remap[old] = dedup[payload]
        else:
            new_index = len(output_values)
            dedup[payload] = new_index
            value_remap[old] = new_index
            output_values.append(payload)

    body = BytesIO()
    body.write(_len_field(L_NAME, scan.name.encode("utf-8")))
    for ordinal, raw in enumerate(kept_features):
        path = f"layer {scan.name!r}.kept_feature[{ordinal}]"
        body.write(
            _rewrite_feature(raw, coord, path, key_remap, value_remap)
        )
    for old in ordered_keys:
        body.write(_len_field(L_KEYS, key_names[old].encode("utf-8")))
    for payload in output_values:
        body.write(_len_field(L_VALUES, payload))
    body.write(_tag(L_VERSION, 0))
    body.write(_encode_varint(scan.version if scan.version else 2))
    body.write(_tag(L_EXTENT, 0))
    body.write(_encode_varint(scan.extent))

    layer_bytes = _len_field(T_LAYERS, body.getvalue())
    if len(layer_bytes) > budget:
        raise OutputTooLargeError(
            coord[0], coord[1], coord[2], len(layer_bytes), budget
        )
    return layer_bytes


def _scan_buffered_feature_tags(
    raw: bytes,
    coord: tuple[int, int, int],
    scan: _LayerScan,
    key_names: list[Optional[str]],
    value_payloads: list[bytes],
) -> tuple[set[int], set[int]]:
    """Return referenced key/value indices from one buffered feature."""
    path = f"layer {scan.name!r}.feature"
    src = RangeReader(
        lambda off, n, raw=raw: raw[off:off + n], 0, len(raw), coord, path
    )
    feature = SubMessage(src, len(raw), coord, path)
    referenced_keys: set[int] = set()
    referenced_values: set[int] = set()
    for field_no, wire in iter_fields(feature):
        if field_no == F_TAGS:
            seg_len = read_varint(feature)
            seg = SubMessage(feature, seg_len, coord, f"{path}.tags")
            tags = []
            while not seg.eof:
                tags.append(read_varint(seg))
            seg.assert_consumed()
            for i in range(0, len(tags), 2):
                old_key, old_val = tags[i], tags[i + 1]
                if old_key >= len(key_names):
                    raise _fail(
                        coord, f"{path}.tags",
                        f"key index {old_key} out of range (layer has "
                        f"{len(key_names)} key(s))",
                    )
                if old_val >= len(value_payloads):
                    raise _fail(
                        coord, f"{path}.tags",
                        f"value index {old_val} out of range (layer has "
                        f"{len(value_payloads)} value(s))",
                    )
                if key_names[old_key] is not None:
                    referenced_keys.add(old_key)
                    referenced_values.add(old_val)
        elif wire == 2:
            read_len_value(feature)
        elif wire == 0:
            read_varint(feature)
        else:
            skip_field(feature, wire)
    feature.assert_consumed()
    return referenced_keys, referenced_values


def pass2_render(
    source, offset: int, length: int, compression: int,
    coord: tuple[int, int, int],
    scans: dict[str, _LayerScan],
    order: list[str],
    budget: int,
) -> bytes:
    """Second streaming read: emit the final, uncompressed MVT tile."""
    reader, is_gzip = _open_tile_reader(source, offset, length, compression, coord)
    output = BytesIO()
    layer_ordinal = 0

    def callback(tile_reader, llen):
        nonlocal layer_ordinal
        name = order[layer_ordinal]
        layer_ordinal += 1
        scan = scans.get(name)
        if scan is None or scan.kept_count == 0:
            # Non-selected layer, or a selected layer with no matches:
            # drain the whole payload without retaining any bytes.
            tile_reader.skip(llen)
            return
        layer_bytes = _pass2_layer(
            tile_reader, llen, coord, scan,
            budget - len(output.getvalue()),
        )
        if layer_bytes is not None:
            output.write(layer_bytes)

    _walk_tile(reader, is_gzip, coord, callback)
    return output.getvalue()
