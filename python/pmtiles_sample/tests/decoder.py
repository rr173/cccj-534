"""Independent MVT decoder used only by tests to validate outputs."""

from __future__ import annotations

import struct
from typing import Any


def read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7


def iter_fields(buf: bytes):
    pos = 0
    while pos < len(buf):
        tag, pos = read_varint(buf, pos)
        field_no, wire = tag >> 3, tag & 7
        if wire == 0:
            value, pos = read_varint(buf, pos)
        elif wire == 2:
            length, pos = read_varint(buf, pos)
            value = buf[pos:pos + length]
            pos += length
        elif wire == 1:
            value = buf[pos:pos + 8]
            pos += 8
        elif wire == 5:
            value = buf[pos:pos + 4]
            pos += 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
        yield field_no, wire, value


def decode_value(payload: bytes) -> tuple[str, Any]:
    for field_no, _wire, value in iter_fields(payload):
        if field_no == 1:
            return "string", value.decode("utf-8")
        if field_no == 2:
            return "float", struct.unpack("<f", value)[0]
        if field_no == 3:
            return "double", struct.unpack("<d", value)[0]
        if field_no == 4:
            # int_value: signed 64-bit varint (two's-complement encoding).
            signed = value - (1 << 64) if value >= (1 << 63) else value
            return "int", signed
        if field_no == 5:
            return "uint", value
        if field_no == 6:
            # sint_value: zigzag-encoded signed integer.
            return "sint", (value >> 1) ^ -(value & 1)
        if field_no == 7:
            return "bool", bool(value)
    raise ValueError("empty Value message")


def decode_tile(raw: bytes) -> dict:
    layers: dict[str, dict] = {}
    for field_no, _wire, layer_bytes in iter_fields(raw):
        if field_no != 3:
            continue
        layer = {
            "keys": [],
            "values": [],
            "features": [],
            "version": 1,
            "extent": 4096,
        }
        name = None
        for lf, _lw, val in iter_fields(layer_bytes):
            if lf == 1:
                name = val.decode("utf-8")
            elif lf == 3:
                layer["keys"].append(val.decode("utf-8"))
            elif lf == 4:
                layer["values"].append(decode_value(val))
            elif lf == 2:
                feature = {"id": None, "tags": [], "type": None,
                           "geometry": b""}
                for ff, _fw, fv in iter_fields(val):
                    if ff == 1:
                        feature["id"] = fv
                    elif ff == 2:
                        pos = 0
                        while pos < len(fv):
                            tag, pos = read_varint(fv, pos)
                            feature["tags"].append(tag)
                    elif ff == 3:
                        feature["type"] = fv
                    elif ff == 4:
                        feature["geometry"] = fv
                layer["features"].append(feature)
            elif lf == 15:
                layer["version"] = val
            elif lf == 16:
                layer["extent"] = val
        layers[name] = layer
    return layers


def feature_attributes(layer: dict, feature: dict) -> dict:
    attrs = {}
    tags = feature["tags"]
    for i in range(0, len(tags), 2):
        key = layer["keys"][tags[i]]
        attrs[key] = layer["values"][tags[i + 1]]
    return attrs
