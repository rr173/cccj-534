"""Apply a correction manifest to a PMTiles v3 archive.

The base archive and the patch archive are addressed by byte ranges.  Only
bytes that are actually referenced by a directory are fetched, and every
stored tile blob is fetched at most once, which keeps the number of bytes
transferred independent of how many coordinates share the same tile body.

The result is written to a path that must not already exist.  All validation
happens before the output path is created; any error leaves the delivery path
absent.
"""

from __future__ import annotations

import bisect
import gzip
import hashlib
import io
import json
import os
import tempfile
from typing import Optional

from .tile import (
    Compression,
    Entry,
    deserialize_header,
    serialize_header,
    SpecVersionUnsupported,
    MagicNumberNotFound,
)

HEADER_LEN = 127
MAX_ROOT_LEN = 16384 - HEADER_LEN
MAX_TILE_ID = (1 << 62) - 1
READ_CHUNK = 64 * 1024
MAX_DIRECTORY_BYTES = 16 * 1024 * 1024

_SHA256_HEX_LEN = 32 * 2


class PatchError(Exception):
    """A malformed input or a manifest/patch mismatch.

    Attributes
    ----------
    input_name: name of the offending input (archive file, manifest, ...)
    region: the region inside that input (e.g. ``header``, ``root directory``)
    message: human readable detail
    """

    def __init__(self, input_name: str, region: str, message: str):
        self.input_name = input_name
        self.region = region
        self.message = message
        super().__init__(f"{input_name}: {region}: {message}")


# ---------------------------------------------------------------------------
# byte sources


class _Source:
    """A small adapter around a range-readable source with optional length."""

    def __init__(self, source, name: str, length: Optional[int]):
        self.name = name
        self.length = length
        if callable(source):
            self._get = source
        elif hasattr(source, "get_bytes"):
            self._get = source.get_bytes
        elif isinstance(source, (bytes, bytearray, memoryview)):
            buf = bytes(source)
            self._get = lambda offset, size: buf[offset : offset + size]
            if self.length is None:
                self.length = len(buf)
        else:
            raise PatchError(name, "source", "not a range-readable byte source")

    def __len__(self):
        return self.length or 0

    def read(self, offset: int, size: int, region: str) -> bytes:
        if size < 0:
            raise PatchError(self.name, region, "negative read length")
        if offset < 0:
            raise PatchError(self.name, region, "negative offset")
        if self.length is not None and offset + size > self.length:
            raise PatchError(
                self.name,
                region,
                f"read of {size} bytes at offset {offset} lies outside the "
                f"archive ({self.length} bytes)",
            )
        try:
            data = self._get(offset, size)
        except PatchError:
            raise
        except Exception as exc:  # source failures are reported, not hidden
            raise PatchError(self.name, region, f"error reading bytes: {exc}")
        data = bytes(data) if not isinstance(data, (bytes, bytearray)) else data
        if len(data) != size:
            raise PatchError(
                self.name,
                region,
                f"short read: wanted {size} bytes at offset {offset}, got "
                f"{len(data)}",
            )
        return data


def _open_file_source(path: str, name: str) -> _Source:
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        raise PatchError(name, "file", f"cannot stat input: {exc}")

    try:
        file_obj = open(path, "rb")
    except OSError as exc:
        raise PatchError(name, "file", f"cannot open input: {exc}")

    def get_bytes(offset, length):
        # os.pread does not disturb a shared file position and, unlike mmap,
        # does not grow the resident set while large tile data is scanned.
        return os.pread(file_obj.fileno(), length, offset)

    source = _Source(get_bytes, name, size)
    source._file_obj = file_obj
    return source


# ---------------------------------------------------------------------------
# directory helpers


def _decompress_internal(raw: bytes, compression, name, region) -> bytes:
    if compression == Compression.GZIP:
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as fh:
                data = fh.read(MAX_DIRECTORY_BYTES + 1)
            # reading to EOF is what surfaces a truncated gzip stream
        except Exception as exc:
            raise PatchError(name, region, f"corrupt compressed section: {exc}")
        if len(data) > MAX_DIRECTORY_BYTES:
            raise PatchError(name, region, "compressed section expands too far")
        return data
    if compression == Compression.NONE:
        if len(raw) > MAX_DIRECTORY_BYTES:
            raise PatchError(name, region, "directory section is too large")
        return raw
    raise PatchError(
        name, region, f"internal compression {compression!r} is not supported"
    )


def _read_varint(data: bytes, pos: int, end: int, name: str, region: str):
    result = 0
    shift = 0
    while True:
        if pos >= end:
            raise PatchError(name, region, "truncated directory integer")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
        if shift > 63:
            raise PatchError(name, region, "directory integer is malformed")


def _parse_directory(raw: bytes, compression, name: str, region: str) -> list[Entry]:
    data = _decompress_internal(raw, compression, name, region)
    end = len(data)
    pos = 0
    num_entries, pos = _read_varint(data, pos, end, name, region)
    # An archive whose patch contains only removals has no tile entries; such
    # an input archive is empty but still well formed.
    if num_entries > (end - pos):
        raise PatchError(name, region, "directory entry count exceeds its bytes")

    entries: list[Entry] = []
    last_id = 0
    for _ in range(num_entries):
        delta, pos = _read_varint(data, pos, end, name, region)
        last_id += delta
        if last_id > MAX_TILE_ID:
            raise PatchError(name, region, "tile id is outside the valid range")
        entries.append(Entry(last_id, 0, 0, 0))

    for i in range(num_entries):
        run, pos = _read_varint(data, pos, end, name, region)
        if run > MAX_TILE_ID + 1:
            raise PatchError(name, region, "tile run length is outside the valid range")
        if run and entries[i].tile_id + run - 1 > MAX_TILE_ID:
            raise PatchError(name, region, "tile run extends past the valid range")
        entries[i].run_length = run

    for i in range(num_entries):
        length, pos = _read_varint(data, pos, end, name, region)
        if length == 0:
            raise PatchError(name, region, "directory entry has zero length")
        entries[i].length = length

    prev_end = 0
    for i in range(num_entries):
        raw_offset, pos = _read_varint(data, pos, end, name, region)
        if i == 0:
            if raw_offset == 0:
                raise PatchError(name, region, "directory entry has an invalid offset")
            offset = raw_offset - 1
        elif raw_offset == 0:
            offset = prev_end
        else:
            offset = raw_offset - 1
        entries[i].offset = offset
        prev_end = offset + entries[i].length

    return entries


# ---------------------------------------------------------------------------
# archive model


class _Archive:
    def __init__(self, source: _Source):
        self.source = source
        self.header = None
        self.metadata_bytes = b""
        self.metadata = {}
        self.tile_entries: list[Entry] = []
        self.tile_data_length = 0
        self.digests: dict[tuple[int, int], str] = {}
        self.spool_offsets: dict[tuple[int, int], int] = {}
        self.lengths: dict[tuple[int, int], int] = {}

    # -- geometry -----------------------------------------------------
    def _read_header(self):
        name = self.source.name
        first = self.source.read(0, HEADER_LEN, "header")
        try:
            header = deserialize_header(first)
        except SpecVersionUnsupported:
            raise PatchError(
                name, "header", "unsupported PMTiles version (expected version 3)"
            )
        except MagicNumberNotFound:
            raise PatchError(name, "header", "bad magic number (expected PMTiles)")
        except (ValueError, IndexError) as exc:
            raise PatchError(name, "header", f"invalid header field: {exc}")
        if header["version"] != 3:
            raise PatchError(name, "header", "unsupported PMTiles version")
        self.header = header


    def _check_section(self, offset_key, length_key, region):
        offset = self.header[offset_key]
        length = self.header[length_key]
        if offset < 0 or length < 0:
            raise PatchError(self.source.name, "header", f"negative {region} bounds")
        limit = self.source.length
        if limit is not None and offset + length > limit:
            raise PatchError(
                self.source.name,
                region,
                f"declared range {offset}..{offset + length} lies outside the "
                f"archive ({limit} bytes)",
            )

    def _read_metadata(self):
        header = self.header
        raw = self.source.read(
            header["metadata_offset"], header["metadata_length"], "metadata"
        )
        try:
            plain = _decompress_internal(
                raw, header["internal_compression"], self.source.name, "metadata"
            )
        except PatchError:
            raise
        try:
            metadata = json.loads(plain.decode("utf-8"))
        except Exception as exc:
            raise PatchError(
                self.source.name, "metadata", f"metadata is not valid JSON: {exc}"
            )
        if not isinstance(metadata, dict):
            raise PatchError(self.source.name, "metadata", "metadata is not an object")
        self.metadata = metadata
        # The stored bytes are copied into the delivery, so they must be
        # compressed with the internal compression the header declares (the
        # result is written with gzip internal compression).
        self.metadata_bytes = raw

    # -- directories --------------------------------------------------
    def _read_directories(self):
        header = self.header
        name = self.source.name
        if header["root_offset"] + header["root_length"] > 16384:
            raise PatchError(
                name,
                "header",
                "root directory is not contained in the first 16384 bytes",
            )
        root_raw = self.source.read(
            header["root_offset"], header["root_length"], "root directory"
        )
        root = _parse_directory(
            root_raw, header["internal_compression"], name, "root directory"
        )

        entries: list[Entry] = []

        def add_leaf(entry: Entry):
            leaf_region = f"leaf directory at offset {entry.offset}"
            start = entry.offset
            length = entry.length
            if start + length > header["leaf_directory_length"]:
                raise PatchError(
                    name,
                    "leaf directories",
                    f"leaf directory reference {start}..{start + length} lies "
                    f"outside the declared leaf directory section "
                    f"({header['leaf_directory_length']} bytes)",
                )
            leaf_raw = self.source.read(
                header["leaf_directory_offset"] + start, length, leaf_region
            )
            leaf = _parse_directory(
                leaf_raw, header["internal_compression"], name, leaf_region
            )
            for item in leaf:
                if item.run_length == 0:
                    raise PatchError(
                        name, leaf_region, "nested leaf directory is not supported"
                    )
                entries.append(item)

        for entry in root:
            if entry.run_length == 0:
                add_leaf(entry)
            else:
                entries.append(entry)

        # Entries must be in strictly ascending tile order: a coordinate may
        # only have one record.  Duplicates, overlaps and out-of-order records
        # are reported as directory errors.
        previous_end = -1
        for entry in entries:
            if entry.tile_id < previous_end:
                raise PatchError(
                    name,
                    "directories",
                    f"tile id {entry.tile_id} has more than one record or "
                    f"records are out of order",
                )
            previous_end = entry.tile_id + max(entry.run_length, 1)
        self.tile_entries = entries

        # every reference must lie inside the declared tile data section
        for entry in entries:
            if entry.offset + entry.length > header["tile_data_length"]:
                raise PatchError(
                    name,
                    "tile data",
                    f"tile reference {entry.offset}..{entry.offset + entry.length} "
                    f"lies outside the declared tile data section "
                    f"({header['tile_data_length']} bytes)",
                )
        self.tile_data_length = header["tile_data_length"]

    def load(self):
        self._read_header()
        self._check_section("root_offset", "root_length", "root directory")
        self._check_section("metadata_offset", "metadata_length", "metadata")
        self._check_section(
            "leaf_directory_offset", "leaf_directory_length", "leaf directories"
        )
        self._check_section("tile_data_offset", "tile_data_length", "tile data")
        self._read_metadata()
        self._read_directories()
        return self

    # -- lookup -------------------------------------------------------
    def find(self, tile_id: int) -> Optional[Entry]:
        entries = self.tile_entries
        lo = 0
        hi = len(entries) - 1
        found = None
        while lo <= hi:
            mid = (lo + hi) // 2
            if entries[mid].tile_id <= tile_id:
                found = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if found is None:
            return None
        entry = entries[found]
        if tile_id < entry.tile_id + entry.run_length:
            return entry
        return None



# ---------------------------------------------------------------------------
# manifest


_REPLACE_WORDS = {"replace", "replacement", "put", "add", "update", "set", "new"}
_REMOVE_WORDS = {"remove", "removal", "delete", "del", "drop", "retract", "unpublish", "withdraw"}
_EXPECTED_KEYS = (
    "expected_sha256",
    "expected",
    "sha256",
    "old_sha256",
    "base_sha256",
)
_EXPECTED_MARKERS = ("expected_state", "expected", "expect")
_NEW_KEYS = ("new_sha256", "new", "patch_sha256", "replacement_sha256")


class _Change:
    __slots__ = ("tile_id", "z", "x", "y", "action", "expected", "new_digest")

    def __init__(self, tile_id, z, x, y, action, expected, new_digest=None):
        self.tile_id = tile_id
        self.z = z
        self.x = x
        self.y = y
        self.action = action  # "replace" or "remove"
        self.expected = expected  # hex string or None
        self.new_digest = new_digest


def _normalise_digest(value, name, region):
    if value is None:
        return None
    if isinstance(value, dict):
        for key in ("sha256", "digest", "value"):
            if key in value:
                return _normalise_digest(value[key], name, region)
        raise PatchError(name, region, "expected digest object has no sha256")
    if not isinstance(value, str):
        raise PatchError(name, region, "digest must be a hex string or null")
    text = value.strip().lower()
    if text.startswith("sha256:"):
        text = text[len("sha256:"):]
    if text in ("missing", "absent", "none", "null", ""):
        return None
    if len(text) != _SHA256_HEX_LEN:
        raise PatchError(name, region, "digest must contain 64 hex characters")
    try:
        int(text, 16)
    except ValueError:
        raise PatchError(name, region, "digest is not hexadecimal")
    return text


def _coord_from_item(item, name, region):
    if "z" in item and "x" in item and "y" in item:
        values = (item["z"], item["x"], item["y"])
    elif "zxy" in item or "tile" in item:
        seq = item.get("zxy", item.get("tile"))
        if isinstance(seq, str):
            seq = seq.replace("/", ",").split(",")
        if not isinstance(seq, (list, tuple)) or len(seq) != 3:
            raise PatchError(name, region, "coordinate must have three components")
        values = tuple(seq)
    elif "coord" in item or "xyz" in item:
        text = item.get("coord", item.get("xyz"))
        if isinstance(text, str):
            text = text.replace("/", ",").split(",")
        if not isinstance(text, (list, tuple)) or len(text) != 3:
            raise PatchError(name, region, "coordinate must have three components")
        values = tuple(text)
    else:
        raise PatchError(name, region, "item has no z/x/y coordinate")

    try:
        z, x, y = (int(v) for v in values)
    except (TypeError, ValueError):
        raise PatchError(name, region, "coordinate components must be integers")

    from .tile import zxy_to_tileid

    try:
        tile_id = zxy_to_tileid(z, x, y)
    except (ValueError, OverflowError) as exc:
        raise PatchError(name, region, f"invalid coordinate: {exc}")
    return tile_id, z, x, y


def _parse_change(item, index, name):
    region = f"item {index}"
    if not isinstance(item, dict):
        raise PatchError(name, region, "manifest item is not an object")
    tile_id, z, x, y = _coord_from_item(item, name, region)
    region = f"item {index} ({z}/{x}/{y})"

    action = item.get("action", item.get("op", item.get("type", item.get("operation"))))
    expected_marker = False
    expected = None
    for key in _EXPECTED_KEYS:
        if key in item:
            expected = _normalise_digest(item[key], name, region)
            expected_marker = True
            break
    if item.get("expected_missing") is True:
        expected = None
        expected_marker = True
    for marker in _EXPECTED_MARKERS:
        if marker in item:
            expected_marker = True
            break
    state = item.get("expected_state", item.get("state"))
    if isinstance(state, str):
        if state.strip().lower() in ("missing", "absent", "none", "null"):
            expected = None
        else:
            raise PatchError(
                name, region, f"unknown expected state {state!r}"
            )

    new_digest = None
    for key in _NEW_KEYS:
        if key in item:
            new_digest = _normalise_digest(item[key], name, region)
            break

    if isinstance(action, str):
        word = action.strip().lower()
        if word in _REPLACE_WORDS:
            action = "replace"
        elif word in _REMOVE_WORDS:
            action = "remove"
        else:
            raise PatchError(name, region, f"unknown action {action!r}")
    elif action is None:
        # infer: a declared absence of the base tile, or a declared new body,
        # means a replacement; otherwise a removal of an existing tile.
        if expected is None and expected_marker:
            # the base tile is declared absent, so the correction must be an
            # addition; the patch archive is the source of the new body.
            action = "replace"
        elif new_digest is not None:
            action = "replace"
        else:
            action = "remove"
    else:
        raise PatchError(name, region, "action must be a string")

    if action == "remove" and expected is None:
        raise PatchError(
            name, region, "a removal must state the expected digest of the old tile"
        )
    return _Change(tile_id, z, x, y, action, expected, new_digest)


def _parse_manifest_json(doc, name):
    if isinstance(doc, list):
        items = doc
    elif isinstance(doc, dict):
        items = None
        for key in ("entries", "items", "changes", "corrections", "patches", "tiles"):
            if key in doc:
                items = doc[key]
                break
        if items is None:
            if "z" in doc and "x" in doc and "y" in doc:
                items = [doc]
            else:
                raise PatchError(
                    name, "manifest", "manifest object has no change list"
                )
        if not isinstance(items, list):
            raise PatchError(name, "manifest", "change list must be an array")
    else:
        raise PatchError(name, "manifest", "manifest must be a JSON array or object")

    changes = []
    seen = {}
    for index, item in enumerate(items):
        change = _parse_change(item, index, name)
        if change.tile_id in seen:
            other = seen[change.tile_id]
            raise PatchError(
                name,
                f"item {index} ({change.z}/{change.x}/{change.y})",
                f"coordinate is listed more than once (also item {other})",
            )
        seen[change.tile_id] = index
        changes.append(change)
    return changes


def _parse_manifest_text(text, name):
    import csv
    import io

    changes = []
    seen = {}
    reader = csv.reader(io.StringIO(text))
    for index, row in enumerate(reader):
        if not row or not "".join(row).strip():
            continue
        if row[0].lstrip().startswith("#"):
            continue
        fields = [f.strip() for f in row]
        if fields and fields[0].lower() in ("z", "zoom"):
            continue  # header row
        if len(fields) < 4:
            raise PatchError(
                name, f"item {index}", "expected z,x,y,action[,expected[,new]]"
            )
        item = {
            "z": fields[0],
            "x": fields[1],
            "y": fields[2],
            "action": fields[3],
        }
        if len(fields) > 4:
            item["expected_sha256"] = fields[4]
        if len(fields) > 5:
            item["new_sha256"] = fields[5]
        if len(fields) > 6:
            raise PatchError(name, f"item {index}", "too many columns")
        change = _parse_change(item, index, name)
        if change.tile_id in seen:
            raise PatchError(
                name,
                f"item {index} ({change.z}/{change.x}/{change.y})",
                "coordinate is listed more than once",
            )
        seen[change.tile_id] = index
        changes.append(change)
    return changes


def _load_manifest(manifest, name="manifest"):
    if isinstance(manifest, (dict, list)):
        return _parse_manifest_json(manifest, name)
    if isinstance(manifest, (bytes, bytearray, memoryview)):
        raw = bytes(manifest)
        try:
            doc = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise PatchError(name, "manifest", f"invalid JSON: {exc}")
        return _parse_manifest_json(doc, name)
    if isinstance(manifest, os.PathLike) or isinstance(manifest, str):
        path = os.fspath(manifest)
        if isinstance(manifest, str) and manifest.lstrip().startswith(("{", "[")):
            try:
                doc = json.loads(manifest)
            except Exception as exc:
                raise PatchError(name, "manifest", f"invalid JSON: {exc}")
            return _parse_manifest_json(doc, name)
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError as exc:
            raise PatchError(name, "file", f"cannot read manifest: {exc}")
        try:
            doc = json.loads(raw.decode("utf-8"))
        except Exception:
            try:
                return _parse_manifest_text(raw.decode("utf-8"), name)
            except PatchError:
                raise PatchError(name, "manifest", "invalid JSON or delimited text")
        return _parse_manifest_json(doc, name)
    raise PatchError(name, "manifest", "unsupported manifest value")


# ---------------------------------------------------------------------------
# fetching / spooling


class _Spool:
    def __init__(self):
        self.f = tempfile.TemporaryFile()
        self.size = 0

    def read_range(self, offset, length):
        self.f.seek(offset)
        remaining = length
        while remaining > 0:
            chunk = self.f.read(min(remaining, READ_CHUNK))
            if not chunk:
                raise PatchError("output", "tile data", "spool file is truncated")
            remaining -= len(chunk)
            yield chunk

    def close(self):
        self.f.close()


def _spool_archive(arch, spool):
    """Fetch every stored blob once, hash it, and spool its bytes."""
    name = arch.source.name
    offsets = sorted(
        {(e.offset, e.length) for e in arch.tile_entries}, key=lambda k: k[0]
    )
    tile_data_offset = arch.header["tile_data_offset"]
    for offset, length in offsets:
        region = f"tile data at offset {offset}"

        digest = hashlib.sha256()
        spool_offset = spool.size
        remaining = length
        pos = 0
        while remaining > 0:
            take = min(remaining, READ_CHUNK)
            chunk = arch.source.read(tile_data_offset + offset + pos, take, region)
            digest.update(chunk)
            spool.f.write(chunk)
            spool.size += len(chunk)
            pos += take
            remaining -= take
        arch.digests[(offset, length)] = digest.hexdigest()
        arch.spool_offsets[(offset, length)] = spool_offset
        arch.lengths[(offset, length)] = length


# ---------------------------------------------------------------------------
# merge


def _entry_key(entry: Entry):
    return (entry.offset, entry.length)


def _first_missing(entry: Entry, present: set):
    """Return the first tile id of ``entry``'s run that is not in ``present``."""
    start = entry.tile_id
    stop = entry.tile_id + entry.run_length
    pos = start
    while pos < stop:
        if pos not in present:
            return pos
        pos += 1
    return None


def _plan_changes(base: _Archive, patch_arch: _Archive, changes):
    applied = []
    conflicts = []
    replace_ids = set()
    remove_ids = set()

    manifest_replace = {c.tile_id for c in changes if c.action == "replace"}

    def describe(tile_id):
        from .tile import tileid_to_zxy

        return "%d/%d/%d" % tileid_to_zxy(tile_id)

    # Each replacement must exist in the patch archive, and each removal must
    # not.  A removal's coordinate cannot be in the patch, so it does not
    # collide with the one-to-one check below.
    for change in changes:
        found = patch_arch.find(change.tile_id)
        if change.action == "replace":
            if found is None:
                raise PatchError(
                    "manifest",
                    f"coordinate {change.z}/{change.x}/{change.y}",
                    "replacement has no tile in the patch archive",
                )
            actual = patch_arch.digests[_entry_key(found)]
            if change.new_digest is not None and change.new_digest != actual:
                raise PatchError(
                    patch_arch.source.name,
                    f"coordinate {change.z}/{change.x}/{change.y}",
                    "patch tile digest does not match the manifest",
                )
        elif found is not None:
            raise PatchError(
                patch_arch.source.name,
                f"coordinate {change.z}/{change.x}/{change.y}",
                "removal has a corresponding tile in the patch archive",
            )

    # every coordinate stored in the patch archive must be listed as a
    # replacement, and every listed replacement must be stored once.
    for entry in patch_arch.tile_entries:
        extra = _first_missing(entry, manifest_replace)
        if extra is not None:
            raise PatchError(
                patch_arch.source.name,
                f"coordinate {describe(extra)}",
                "patch archive has a tile that the manifest does not list for "
                "replacement",
            )

    for tile_id in manifest_replace:
        if patch_arch.find(tile_id) is None:
            raise PatchError(
                "manifest",
                f"coordinate {describe(tile_id)}",
                "replacement is listed but the patch archive has no such tile",
            )

    for change in changes:
        base_entry = base.find(change.tile_id)
        actual = base.digests[_entry_key(base_entry)] if base_entry is not None else None

        if change.expected is None:
            ok = base_entry is None
        else:
            ok = actual == change.expected

        if not ok:
            conflicts.append(
                {
                    "z": change.z,
                    "x": change.x,
                    "y": change.y,
                    "action": change.action,
                    "expected_sha256": change.expected,
                    "actual_sha256": actual,
                    "actual": "missing" if actual is None else actual,
                }
            )
            continue

        if change.action == "replace":
            replace_ids.add(change.tile_id)
        else:
            remove_ids.add(change.tile_id)
        applied.append(
            {"z": change.z, "x": change.x, "y": change.y, "action": change.action}
        )

    return applied, conflicts, replace_ids, remove_ids


def _emit_records(base: _Archive, patch_arch: _Archive, replace_ids, remove_ids):
    """Yield (tile_id, span_length, tag, key) records in tile-id order.

    Unchanged runs from the base archive are yielded as whole spans, so cost
    does not grow with the number of coordinates when only a few are
    corrected.  ``tag`` is ``"b"`` for a base body and ``"p"`` for a patch
    body.
    """
    replace_sorted = sorted(replace_ids)
    remove_sorted = sorted(remove_ids)
    replacement_key = {}
    additions = []
    for tile_id in replace_sorted:
        entry = patch_arch.find(tile_id)
        replacement_key[tile_id] = _entry_key(entry)
        if base.find(tile_id) is None:
            additions.append(tile_id)

    def inside(sorted_ids, low, high):
        return sorted_ids[
            bisect.bisect_left(sorted_ids, low) : bisect.bisect_left(sorted_ids, high)
        ]

    def replacements_in(low, high):
        return inside(replace_sorted, low, high)

    def removals_in(low, high):
        return inside(remove_sorted, low, high)

    def emit_entry(entry):
        start = entry.tile_id
        stop = start + entry.run_length
        cursor = start
        replace_here = replacements_in(start, stop)
        remove_here = removals_in(start, stop)
        for change_id in sorted(set(replace_here) | set(remove_here)):
            if change_id > cursor:
                yield cursor, change_id - cursor, "b", _entry_key(entry)
            if change_id in replace_ids:
                yield change_id, 1, "p", replacement_key[change_id]
            cursor = change_id + 1
        if cursor < stop:
            yield cursor, stop - cursor, "b", _entry_key(entry)

    def merge(stream_a, stream_b):
        # both streams are ordered by tile id
        a = next(stream_a, None)
        b = next(stream_b, None)
        while a is not None or b is not None:
            if b is None or (a is not None and a[0] <= b[0]):
                yield a
                a = next(stream_a, None)
            else:
                yield b
                b = next(stream_b, None)

    base_stream = (r for entry in base.tile_entries for r in emit_entry(entry))
    addition_stream = (
        (tile_id, 1, "p", replacement_key[tile_id]) for tile_id in additions
    )
    for record in merge(base_stream, addition_stream):
        yield record


def _build_output(
    base: _Archive,
    patch_arch: _Archive,
    spool: _Spool,
    output_path: str,
    replace_ids,
    remove_ids,
):
    from .tile import tileid_to_zxy
    from .writer import optimize_directories

    records = _emit_records(base, patch_arch, replace_ids, remove_ids)

    # Group contiguous coordinates that share the same body into runs and
    # assign a compact, deduplicated layout in the tile data section.  Bodies
    # with equal digests (even from different archives) share one copy.
    digest_to_offset: dict[str, int] = {}
    blob_lengths: list[int] = []
    blobs: list[tuple[int, int]] = []  # (spool offset, length) in new order
    data_length = 0

    def blob_for(tag, key):
        nonlocal data_length
        source = base if tag == "b" else patch_arch
        digest = source.digests[key]
        if digest not in digest_to_offset:
            digest_to_offset[digest] = data_length
            blob_lengths.append(source.lengths[key])
            blobs.append((source.spool_offsets[key], source.lengths[key]))
            data_length += blob_lengths[-1]
        return digest

    entries: list[Entry] = []
    pending = None  # (first tile id, run length, digest)
    offsets_by_blob_index = []
    delivered = 0
    for tile_id, span, tag, key in records:
        delivered += span
        digest = blob_for(tag, key)
        if (
            pending is not None
            and pending[2] == digest
            and pending[0] + pending[1] == tile_id
        ):
            pending = (pending[0], pending[1] + span, digest)
            continue
        if pending is not None:
            entries.append(Entry(pending[0], 0, 0, pending[1]))
            offsets_by_blob_index.append(digest_to_offset[pending[2]])
        pending = (tile_id, span, digest)
    if pending is not None:
        entries.append(Entry(pending[0], 0, 0, pending[1]))
        offsets_by_blob_index.append(digest_to_offset[pending[2]])

    if not entries:
        raise PatchError(
            "output", "result", "no tiles remain; cannot deliver an empty archive"
        )

    for entry, offset in zip(entries, offsets_by_blob_index):
        entry.offset = offset

    addressed = delivered
    min_zoom = tileid_to_zxy(entries[0].tile_id)[0]
    last = entries[-1]
    max_zoom = tileid_to_zxy(last.tile_id + last.run_length - 1)[0]

    length_by_offset = {}
    running = 0
    for length in blob_lengths:
        length_by_offset[running] = length
        running += length
    for entry in entries:
        entry.length = length_by_offset[entry.offset]

    root_bytes, leaves_bytes, _ = optimize_directories(entries, MAX_ROOT_LEN)
    if len(root_bytes) > MAX_ROOT_LEN:
        raise PatchError("output", "root directory", "root directory is too large")

    header = dict(base.header)
    header["clustered"] = False
    header["internal_compression"] = Compression.GZIP
    header["tile_compression"] = base.header["tile_compression"]
    header["tile_type"] = base.header["tile_type"]
    header["min_zoom"] = min_zoom
    header["max_zoom"] = max_zoom
    header["addressed_tiles_count"] = addressed
    header["tile_entries_count"] = len(entries)
    header["tile_contents_count"] = len(blobs)
    header["root_offset"] = HEADER_LEN
    header["root_length"] = len(root_bytes)
    header["metadata_offset"] = HEADER_LEN + len(root_bytes)
    header["metadata_length"] = len(base.metadata_bytes)
    header["leaf_directory_offset"] = header["metadata_offset"] + header["metadata_length"]
    header["leaf_directory_length"] = len(leaves_bytes)
    header["tile_data_offset"] = (
        header["leaf_directory_offset"] + header["leaf_directory_length"]
    )
    header["tile_data_length"] = data_length
    header_bytes = serialize_header(header)

    if len(header_bytes) != HEADER_LEN:
        raise PatchError("output", "header", "serialized header has the wrong size")

    directory = os.path.dirname(os.path.abspath(output_path))
    try:
        fd, temp_path = tempfile.mkstemp(prefix=".pmtiles-patch-", dir=directory)
    except OSError as exc:
        raise PatchError("output", "file", f"cannot create output file: {exc}")

    try:
        with os.fdopen(fd, "wb") as out:
            out.write(header_bytes)
            out.write(root_bytes)
            out.write(base.metadata_bytes)
            out.write(leaves_bytes)
            for spool_offset, length in blobs:
                for chunk in spool.read_range(spool_offset, length):
                    out.write(chunk)
        os.chmod(temp_path, 0o644)
        os.replace(temp_path, output_path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise

    return {
        "output": output_path,
        "tile_count": addressed,
        "tile_entries_count": len(entries),
        "tile_contents_count": len(blobs),
        "tile_data_length": data_length,
        "min_zoom": min_zoom,
        "max_zoom": max_zoom,
    }


# ---------------------------------------------------------------------------
# public API


def _open_archive(source, name):
    if isinstance(source, os.PathLike) or isinstance(source, str):
        arch_source = _open_file_source(os.fspath(source), name)
        arch_source.name = os.fspath(source)
        return arch_source
    if isinstance(source, (bytes, bytearray, memoryview)):
        return _Source(bytes(source), name, None)
    if callable(source):
        return _Source(source, name, None)
    getter_name = None
    for candidate in ("get_bytes", "read_range", "get_range", "read_at"):
        if hasattr(source, candidate):
            getter_name = candidate
            break
    if getter_name is not None:
        length = getattr(source, "length", getattr(source, "size", None))
        if length is None:
            try:
                length = len(source)
            except TypeError:
                length = None
        if length is None and hasattr(source, "fileno"):
            try:
                length = os.fstat(source.fileno()).st_size
            except OSError:
                length = None
        getter = getattr(source, getter_name)

        def get_bytes(offset, size, _getter=getter):
            return _getter(offset, size)

        return _Source(get_bytes, name, length)
    if hasattr(source, "read") and hasattr(source, "seek"):
        try:
            length = os.fstat(source.fileno()).st_size

            def get_bytes(offset, length_wanted):
                return os.pread(source.fileno(), length_wanted, offset)

            return _Source(get_bytes, name, length)
        except (OSError, ValueError, AttributeError):
            # in-memory or otherwise non-file-descriptor streams
            try:
                source.seek(0)
                buf = source.read()
            except Exception as exc:
                raise PatchError(name, "source", f"cannot read source: {exc}")
            return _Source(bytes(buf), name, len(buf))
    raise PatchError(name, "source", "not a range-readable byte source")


def apply_patch(base, patch_source, manifest, output, manifest_name="manifest"):
    """Apply corrections to ``base`` and write a delivery archive.

    Parameters
    ----------
    base: path, bytes or range-readable source
    patch_source: path, bytes or range-readable source of the patch archive
    manifest: path, dict, list or JSON text/bytes describing the corrections
    output: path that must not exist yet

    Returns a dict with ``applied`` and ``conflicts`` lists and delivery
    statistics.  Raises :class:`PatchError` (naming the input and region)
    without creating ``output`` when an input or the manifest is invalid.
    """
    base_label = (
        os.fspath(base) if isinstance(base, (str, os.PathLike)) else "base archive"
    )
    patch_label = (
        os.fspath(patch_source)
        if isinstance(patch_source, (str, os.PathLike))
        else "patch archive"
    )
    manifest_is_text = isinstance(manifest, str) and manifest.lstrip().startswith(
        ("{", "[")
    )
    if isinstance(manifest, os.PathLike) or (
        isinstance(manifest, str) and not manifest_is_text
    ):
        manifest_label = os.fspath(manifest)
    else:
        manifest_label = manifest_name

    sources = []
    try:
        sources.append(_open_archive(base, base_label))
        sources.append(_open_archive(patch_source, patch_label))
        if not isinstance(output, (str, os.PathLike)) or not os.fspath(output):
            raise PatchError("output", "path", "a delivery path is required")
        output = os.fspath(output)
        if os.path.exists(output):
            raise PatchError("output", "path", "delivery path already exists")

        base_arch = _Archive(sources[0]).load()
        patch_arch = _Archive(sources[1]).load()

        for arch in (base_arch, patch_arch):
            if arch.header["internal_compression"] != Compression.GZIP:
                raise PatchError(
                    arch.source.name,
                    "header",
                    "internal directory compression must be gzip",
                )
        if base_arch.header["tile_type"] != patch_arch.header["tile_type"]:
            raise PatchError(
                patch_arch.source.name,
                "header",
                "tile type differs from the base archive",
            )
        if (
            base_arch.header["tile_compression"]
            != patch_arch.header["tile_compression"]
        ):
            raise PatchError(
                patch_arch.source.name,
                "header",
                "tile compression differs from the base archive",
            )

        changes = _load_manifest(manifest, manifest_label)

        spool = _Spool()
        try:
            _spool_archive(base_arch, spool)
            _spool_archive(patch_arch, spool)
            applied, conflicts, replace_ids, remove_ids = _plan_changes(
                base_arch, patch_arch, changes
            )
            result = _build_output(
                base_arch, patch_arch, spool, output, replace_ids, remove_ids
            )
        finally:
            spool.close()

        result["applied"] = applied
        result["conflicts"] = conflicts
        result["applied_count"] = len(applied)
        result["conflict_count"] = len(conflicts)
        return result
    finally:
        for source in sources:
            file_obj = getattr(source, "_file_obj", None)
            if file_obj is not None:
                file_obj.close()


# friendly alias
patch = apply_patch
