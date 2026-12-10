"""Hand-rolled protobuf/MVT/PMTiles builders for tests.

No third-party protobuf library is available in this environment, so the
fixtures encode the small subset of wire-format primitives the tests need
directly.  Everything here lives in the test tree and is never imported by
the package under test.
"""

from __future__ import annotations

import gzip
import struct
from typing import Iterable

# --------------------------------------------------------------------------- #
# Generic protobuf wire primitives
# --------------------------------------------------------------------------- #


def varint(value: int) -> bytes:
    if value < 0:
        # Encode as the 64-bit two's-complement form, like protobuf int64.
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def tag(field_no: int, wire: int) -> bytes:
    return varint((field_no << 3) | wire)


def len_field(field_no: int, payload: bytes) -> bytes:
    return tag(field_no, 2) + varint(len(payload)) + payload


def varint_field(field_no: int, value: int) -> bytes:
    return tag(field_no, 0) + varint(value)


def fixed32_field(field_no: int, value: float) -> bytes:
    return tag(field_no, 5) + struct.pack("<f", value)


def fixed64_field(field_no: int, value: float) -> bytes:
    return tag(field_no, 1) + struct.pack("<d", value)


# --------------------------------------------------------------------------- #
# MVT Value messages (field numbers follow vector_tile.proto)
# --------------------------------------------------------------------------- #


def value_string(text: str) -> bytes:
    return len_field(1, text.encode("utf-8"))


def value_float(number: float) -> bytes:
    return fixed32_field(2, number)


def value_double(number: float) -> bytes:
    return fixed64_field(3, number)


def value_int(number: int) -> bytes:
    return varint_field(4, number)


def value_uint(number: int) -> bytes:
    return varint_field(5, number)


def value_sint(number: int) -> bytes:
    return varint_field(6, (number << 1) ^ (number >> 63))


def value_bool(flag: bool) -> bytes:
    return varint_field(7, 1 if flag else 0)


def zigzag(number: int) -> int:
    return (number << 1) ^ (number >> 63)


def feature(
    feature_id: int | None,
    tags: Iterable[int],
    geom_type: int,
    geometry_commands: Iterable[tuple[int, int, list[tuple[int, int]]]],
) -> bytes:
    """Build a Feature.

    ``geometry_commands`` is a list of ``(command_id, count, points)``;
    ClosePath uses an empty point list.
    """
    body = bytearray()
    if feature_id is not None:
        body += varint_field(1, feature_id)
    tag_pairs = list(tags)
    if tag_pairs:
        packed = b"".join(varint(t) for t in tag_pairs)
        body += len_field(2, packed)
    body += varint_field(3, geom_type)
    geom = bytearray()
    for command_id, count, points in geometry_commands:
        geom += varint((count << 3) | command_id)
        if command_id != 7:
            for dx, dy in points:
                geom += varint(zigzag(dx))
                geom += varint(zigzag(dy))
    body += len_field(4, bytes(geom))
    return bytes(body)


def layer(
    name: str,
    features: list[bytes],
    keys: list[str],
    values: list[bytes],
    version: int = 2,
    extent: int = 4096,
    *,
    order: str = "normal",
) -> bytes:
    """Build a Layer.

    ``order='trailing_tables'`` emits every feature before the key/value
    tables, which is legal per the MVT spec and must be supported.
    """
    body = bytearray()
    body += len_field(1, name.encode("utf-8"))

    def emit_tables() -> None:
        nonlocal body
        for key in keys:
            body += len_field(3, key.encode("utf-8"))
        for value_msg in values:
            body += len_field(4, value_msg)

    if order != "trailing_tables":
        emit_tables()
    for feat in features:
        body += len_field(2, feat)
    if order == "trailing_tables":
        emit_tables()
    body += varint_field(15, version)
    body += varint_field(16, extent)
    return len_field(3, bytes(body))


def tile(*layer_messages: bytes) -> bytes:
    return b"".join(layer_messages)


# --------------------------------------------------------------------------- #
# Minimal PMTiles v3 archive builder
# --------------------------------------------------------------------------- #


def _directory(entries: list[tuple[int, int, int, int]]) -> bytes:
    """Encode entries as (tile_id, run_length, length, offset)."""
    out = bytearray()
    out += varint(len(entries))
    last_id = 0
    for tile_id, _run, _length, _offset in entries:
        out += varint(tile_id - last_id)
        last_id = tile_id
    for _id, run, _length, _offset in entries:
        out += varint(run)
    for _id, _run, length, _offset in entries:
        out += varint(length)
    prev_offset = None
    for i, (_id, _run, length, offset) in enumerate(entries):
        if i > 0 and offset == prev_offset:
            out += varint(0)
        else:
            out += varint(offset + 1)
        prev_offset = offset
    return gzip.compress(bytes(out), mtime=0)


def build_archive(
    tile_blobs: dict[tuple[int, int, int], bytes],
    *,
    tile_compression: int = 2,
) -> bytes:
    """Pack ``{(z,x,y): raw_or_gzip_tile}`` into a single-tile-data archive.

    Tile blobs are stored verbatim, so tests can inject corrupted gzip or
    malformed MVT payloads.
    """
    from pmtiles_sample.archive import zxy_to_tileid

    prepared = []
    data = bytearray()
    for (z, x, y), blob in sorted(
        tile_blobs.items(), key=lambda item: zxy_to_tileid(*item[0])
    ):
        tile_id = zxy_to_tileid(z, x, y)
        prepared.append((tile_id, 1, len(blob), len(data)))
        data += blob

    root = _directory(prepared)
    header = bytearray(127)
    header[0:7] = b"PMTiles"
    header[7] = 3
    root_offset = 127
    root_length = len(root)
    tile_data_offset = root_offset + root_length

    def u64(pos: int, value: int) -> None:
        header[pos:pos + 8] = value.to_bytes(8, "little")

    u64(8, root_offset)
    u64(16, root_length)
    u64(24, 0)       # metadata offset
    u64(32, 0)       # metadata length
    u64(40, 0)       # leaf directory offset
    u64(48, 0)       # leaf directory length
    u64(56, tile_data_offset)
    u64(64, len(data))
    u64(72, len(prepared))  # addressed tiles
    u64(80, len(prepared))  # tile entries
    u64(88, len(prepared))  # tile contents
    header[96] = 1          # clustered
    header[97] = 2          # internal compression: gzip
    header[98] = tile_compression
    header[99] = 1          # tile type MVT
    header[100] = 0         # min zoom
    header[101] = 15        # max zoom
    return bytes(header) + root + bytes(data)


def gzip_bytes(payload: bytes) -> bytes:
    return gzip.compress(payload, mtime=0)
