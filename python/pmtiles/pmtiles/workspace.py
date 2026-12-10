"""Reopenable local tile editing workspaces over a fixed PMTiles v3 base.

A :class:`TileWorkspace` is a durable, versioned overlay on top of an
unchanged PMTiles v3 archive.  The base archive is opened read-only and is
never modified.  Every committed batch is atomic and receives a monotonic
integer version (version ``0`` is the base itself).

Storage model
-------------
* Tile bodies are immutable, content-addressed blobs under ``blobs/``.  The
  bytes stored are exactly the bytes found in the base archive or supplied by
  a committer -- no transcoding happens; the base's ``tile_type`` and
  ``tile_compression`` are recorded and reported.
* Each committed batch is one immutable ``versions/v<N>.json`` record that
  lists the coordinate changes (``put`` with a blob reference or ``remove``
  tombstone).  A commit is acknowledged only after its blobs, its version
  record and the state pointer have been atomically persisted and fsynced.
* A read-only :class:`Snapshot` pins one version.  It resolves the full
  coordinate overlay at open time and keeps the blobs it needs alive for the
  lifetime of the snapshot, so later compaction cannot affect it and every
  coordinate of that version remains readable, including coordinates that were
  never read from the snapshot before.
* An admin may designate a committed version as the monotonic *retention
  start* (checkpoint).  Compaction writes a full overlay manifest at the
  checkpoint, deletes version records older than the checkpoint and garbage
  collects blobs no longer referenced by retained versions, the checkpoint or
  open snapshots.  New snapshots at versions older than the checkpoint raise
  :class:`VersionExpired`; snapshots already open keep working.

All metadata mutations use atomic temp-file + ``os.replace`` + directory
fsync sequences, so a process killed at any point leaves either the old
complete state or the new complete state; on reopen the workspace recovers,
removes partial temp files and can continue reading, committing and
compacting.

The module also provides :class:`WorkspaceHTTPServer` (a threaded, stdlib-only
HTTP service) and :class:`WorkspaceClient` so the same workspace can be
managed by one Python process and serve many concurrent callers.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import threading
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import urlparse

from .tile import (
    Compression,
    deserialize_header,
    zxy_to_tileid,
)
from .patch import _parse_directory

__all__ = [
    "TileWorkspace",
    "Workspace",
    "TileEditWorkspace",
    "LocalTileWorkspace",
    "Snapshot",
    "RemoteSnapshot",
    "TileChange",
    "CompactionJob",
    "WorkspaceError",
    "WorkspaceOpenError",
    "WorkspaceLocked",
    "InvalidBatch",
    "InvalidCoordinate",
    "VersionError",
    "VersionNotFound",
    "VersionExpired",
    "RetentionRegression",
    "SnapshotClosed",
    "WorkspaceClosed",
    "WorkspaceHTTPError",
    "WorkspaceHTTPServer",
    "WorkspaceClient",
    "open_workspace",
    "measure_workspace_disk",
    "main",
]

FORMAT_WORKSPACE = "pmtiles-tile-workspace/1"
FORMAT_STATE = "pmtiles-tile-workspace-state/1"
FORMAT_VERSION = "pmtiles-tile-workspace-version/1"
FORMAT_CHECKPOINT = "pmtiles-tile-workspace-checkpoint/1"

HEADER_LEN = 127
TMP_SUFFIXES = (".tmp", ".part")

_PUT_WORDS = {
    "put", "replace", "replacement", "add", "addition", "update", "set",
    "write", "upsert", "new", "create", "cover", "overwrite",
}
_REMOVE_WORDS = {
    "remove", "removal", "delete", "del", "drop", "retract", "withdraw",
    "tombstone", "erase", "unpublish",
}

_DATA_KEYS = (
    "data", "tile", "body", "payload", "bytes", "content", "tile_data",
    "data_b64", "data_base64", "b64", "base64", "data_hex", "hex",
)


# ---------------------------------------------------------------------------
# errors
# ---------------------------------------------------------------------------


class WorkspaceError(Exception):
    """Base class for all workspace errors."""

    code = "workspace_error"
    http_status = 500

    def __init__(self, message: str = "", *, code: Optional[str] = None):
        super().__init__(message or self.__class__.__name__)
        if code:
            self.code = code


class WorkspaceOpenError(WorkspaceError):
    code = "workspace_open_failed"
    http_status = 400


class WorkspaceLocked(WorkspaceOpenError):
    code = "workspace_locked"
    http_status = 409


class InvalidBatch(WorkspaceError):
    code = "invalid_batch"
    http_status = 400


class InvalidCoordinate(InvalidBatch):
    code = "invalid_coordinate"
    http_status = 400


class VersionError(WorkspaceError):
    code = "version_error"
    http_status = 404


class VersionNotFound(VersionError):
    code = "version_not_found"
    http_status = 404


class VersionExpired(VersionError):
    """A version older than the retention start cannot be opened anew."""

    code = "version_expired"
    http_status = 410


class RetentionRegression(WorkspaceError):
    code = "retention_regression"
    http_status = 409


class SnapshotClosed(WorkspaceError):
    code = "snapshot_closed"
    http_status = 409


class WorkspaceClosed(WorkspaceError):
    code = "workspace_closed"
    http_status = 409


class WorkspaceHTTPError(WorkspaceError):
    """Raised by :class:`WorkspaceClient` for non-2xx responses."""

    def __init__(self, status: int, code: str, message: str, body: Any = None):
        self.http_status = status
        self.code = code
        self.body = body
        super().__init__(f"HTTP {status} {code}: {message}", code=code)


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _fsync_directory(path: str) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_bytes(path: str, data: bytes, mode: int = 0o644) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", suffix=".part", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        _fsync_directory(directory)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _atomic_write_json(path: str, obj: Any) -> None:
    payload = json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=False)
    _atomic_write_bytes(path, payload.encode("utf-8"))


def _read_json(path: str) -> Any:
    with open(path, "rb") as fh:
        return json.loads(fh.read().decode("utf-8"))


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _is_temp_name(name: str) -> bool:
    if name.startswith(".tmp-"):
        return True
    if name.endswith(TMP_SUFFIXES):
        return True
    # blob temps look like ".<digest>-<random>.tmp"
    if ".tmp-" in name or name.endswith(".tmp"):
        return True
    return False


def measure_workspace_disk(
    root: str, pids: Optional[list[int]] = None
) -> dict[str, int]:
    """Measure actually allocated disk blocks under ``root``.

    Directory entries are summed with ``st_blocks * 512`` (allocated blocks,
    not apparent size).  Open file descriptors of ``pids`` (default: the
    current process) that point inside ``root`` are inspected via ``/proc``.
    Only unlinked (``(deleted)``) open files are added on top of the directory
    walk, because live open files already have a directory entry and are
    counted by the walk -- this mirrors the usual "du plus still-open old
    files" accounting.
    """
    root = os.path.abspath(root)
    directory_allocated = 0
    file_count = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            directory_allocated += st.st_blocks * 512
            file_count += 1

    open_deleted_allocated = 0
    open_deleted_count = 0
    open_live_count = 0
    if pids is None:
        pids = [os.getpid()]
    for pid in pids:
        fd_dir = f"/proc/{pid}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd_name in fds:
            link_path = os.path.join(fd_dir, fd_name)
            try:
                target = os.readlink(link_path)
            except OSError:
                continue
            # /proc/pid/fd targets look like "/path/to/file (deleted)"
            target_clean = target[: -len(" (deleted)")] if target.endswith(" (deleted)") else target
            inside = target_clean == root or target_clean.startswith(root + os.sep)
            if not inside:
                continue
            try:
                st = os.stat(link_path)  # follows the symlink, also for deleted
            except OSError:
                continue
            if target.endswith(" (deleted)"):
                open_deleted_allocated += st.st_blocks * 512
                open_deleted_count += 1
            else:
                open_live_count += 1

    return {
        "directory_allocated_bytes": directory_allocated,
        "open_deleted_allocated_bytes": open_deleted_allocated,
        "total_allocated_bytes": directory_allocated + open_deleted_allocated,
        "file_count": file_count,
        "open_deleted_fd_count": open_deleted_count,
        "open_live_fd_count": open_live_count,
    }


# ---------------------------------------------------------------------------
# base PMTiles reader (range reads, stored bytes only)
# ---------------------------------------------------------------------------


class _BaseArchive:
    """Read-only handle to the fixed PMTiles v3 base archive."""

    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        if not os.path.isfile(self.path):
            raise WorkspaceOpenError(f"base PMTiles archive does not exist: {path}")
        self.size = os.path.getsize(self.path)
        self.sha256 = _sha256_file(self.path)
        self._fd = os.open(self.path, os.O_RDONLY)
        try:
            header_bytes = os.pread(self._fd, HEADER_LEN, 0)
            if len(header_bytes) != HEADER_LEN:
                raise WorkspaceOpenError("base archive is shorter than its 127-byte header")
            try:
                self.header = deserialize_header(header_bytes)
            except Exception as exc:
                raise WorkspaceOpenError(f"cannot read PMTiles header: {exc}") from exc
            if self.header.get("version") != 3:
                raise WorkspaceOpenError(
                    f"unsupported PMTiles version {self.header.get('version')} (expected 3)"
                )
            self._entries = self._load_directories()
            self.metadata = self._load_metadata()
        except BaseException:
            os.close(self._fd)
            raise

    def close(self) -> None:
        try:
            os.close(self._fd)
        except OSError:
            pass

    def _pread(self, offset: int, length: int, region: str) -> bytes:
        if length == 0:
            return b""
        data = os.pread(self._fd, length, offset)
        if len(data) != length:
            raise WorkspaceOpenError(
                f"base archive {region}: short read at offset {offset} "
                f"(wanted {length}, got {len(data)})"
            )
        return data

    def _load_directories(self) -> list:
        h = self.header
        root_raw = self._pread(h["root_offset"], h["root_length"], "root directory")
        root = _parse_directory(
            root_raw, h["internal_compression"], self.path, "root directory"
        )
        entries: list = []
        for entry in root:
            if entry.run_length == 0:
                leaf_raw = self._pread(
                    h["leaf_directory_offset"] + entry.offset,
                    entry.length,
                    "leaf directory",
                )
                leaf = _parse_directory(
                    leaf_raw,
                    h["internal_compression"],
                    self.path,
                    f"leaf directory at {entry.offset}",
                )
                entries.extend(leaf)
            else:
                entries.append(entry)
        entries.sort(key=lambda e: e.tile_id)
        previous_end = -1
        for entry in entries:
            if entry.tile_id < previous_end:
                raise WorkspaceOpenError(
                    f"base archive {self.path}: duplicate or out-of-order tile directory record"
                )
            previous_end = entry.tile_id + max(entry.run_length, 1)
        for entry in entries:
            if entry.offset + entry.length > h["tile_data_length"]:
                raise WorkspaceOpenError(
                    f"base archive {self.path}: tile reference lies outside tile data section"
                )
        return entries

    def _load_metadata(self) -> dict:
        h = self.header
        raw = self._pread(h["metadata_offset"], h["metadata_length"], "metadata")
        compression = h["internal_compression"]
        if compression == Compression.GZIP:
            import gzip
            import io

            try:
                plain = gzip.GzipFile(fileobj=io.BytesIO(raw)).read(16 * 1024 * 1024 + 1)
            except Exception as exc:
                raise WorkspaceOpenError(f"base metadata is corrupt gzip: {exc}") from exc
        elif compression == Compression.NONE:
            plain = raw
        else:
            # Metadata compression is gzip/none in PMTiles v3; keep raw if the
            # enum is something unusual and let json decide.
            plain = raw
        try:
            doc = json.loads(plain.decode("utf-8"))
        except Exception as exc:
            raise WorkspaceOpenError(f"base metadata is not valid JSON: {exc}") from exc
        return doc if isinstance(doc, dict) else {}

    def find_entry(self, tile_id: int):
        entries = self._entries
        lo, hi = 0, len(entries) - 1
        found = None
        while lo <= hi:
            mid = (lo + hi) // 2
            if entries[mid].tile_id <= tile_id:
                found = entries[mid]
                lo = mid + 1
            else:
                hi = mid - 1
        if found is None:
            return None
        if tile_id < found.tile_id + found.run_length:
            return found
        return None

    def read_tile_id(self, tile_id: int) -> Optional[bytes]:
        entry = self.find_entry(tile_id)
        if entry is None:
            return None
        h = self.header
        return self._pread(
            h["tile_data_offset"] + entry.offset, entry.length, "tile body"
        )

    def read_xyz(self, z: int, x: int, y: int) -> Optional[bytes]:
        return self.read_tile_id(zxy_to_tileid(z, x, y))

    def descriptor(self) -> dict[str, Any]:
        h = self.header

        def enum_value(key: str) -> int:
            value = h[key]
            return value.value if hasattr(value, "value") else int(value)

        def enum_name(key: str) -> str:
            value = h[key]
            return value.name if hasattr(value, "name") else str(value)

        return {
            "path": self.path,
            "size": self.size,
            "sha256": self.sha256,
            "tile_type": enum_name("tile_type"),
            "tile_type_value": enum_value("tile_type"),
            "tile_compression": enum_name("tile_compression"),
            "tile_compression_value": enum_value("tile_compression"),
            "internal_compression": enum_name("internal_compression"),
            "internal_compression_value": enum_value("internal_compression"),
            "min_zoom": h["min_zoom"],
            "max_zoom": h["max_zoom"],
            "metadata": self.metadata,
            "tile_entry_count": len(self._entries),
        }


# ---------------------------------------------------------------------------
# change model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TileChange:
    """One coordinate change in a batch.

    ``op`` is ``"put"`` (replace or add; ``data`` is the exact stored tile
    bytes) or ``"remove"`` (tombstone).
    """

    z: int
    x: int
    y: int
    op: str = "put"
    data: Optional[bytes] = None
    sha256: Optional[str] = None

    def coordinate(self) -> tuple[int, int, int]:
        return (self.z, self.x, self.y)


def _coord_from_mapping(item: dict) -> tuple[int, int, int]:
    if all(k in item for k in ("z", "x", "y")):
        values = (item["z"], item["x"], item["y"])
    elif "zxy" in item or "tile" in item:
        seq = item.get("zxy", item.get("tile"))
        if isinstance(seq, str):
            seq = seq.replace("/", ",").split(",")
        if not isinstance(seq, (list, tuple)) or len(seq) != 3:
            raise InvalidCoordinate("coordinate must have three components z/x/y")
        values = tuple(seq)
    elif "coord" in item or "xyz" in item:
        text = item.get("coord", item.get("xyz"))
        if isinstance(text, str):
            text = text.replace("/", ",").split(",")
        if not isinstance(text, (list, tuple)) or len(text) != 3:
            raise InvalidCoordinate("coordinate must have three components z/x/y")
        values = tuple(text)
    else:
        raise InvalidCoordinate("change has no z/x/y coordinate")
    try:
        z, x, y = (int(v) for v in values)
    except (TypeError, ValueError) as exc:
        raise InvalidCoordinate(f"coordinate components must be integers: {exc}") from exc
    try:
        zxy_to_tileid(z, x, y)  # validation / bounds
    except (ValueError, OverflowError) as exc:
        raise InvalidCoordinate(f"invalid XYZ coordinate {z}/{x}/{y}: {exc}") from exc
    return z, x, y


def _decode_data_value(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, str):
        # A plain string is ambiguous; callers should use *_b64/*_hex keys.
        return value.encode("utf-8")
    raise InvalidBatch("tile data must be bytes")


def _extract_data(item: dict) -> tuple[Optional[bytes], bool]:
    """Return (data, data_present)."""
    for key in _DATA_KEYS:
        if key not in item or item[key] is None:
            continue
        value = item[key]
        if key in ("data_b64", "data_base64", "b64", "base64"):
            if not isinstance(value, str):
                raise InvalidBatch(f"{key} must be a base64 string")
            try:
                return base64.b64decode(value, validate=True), True
            except Exception as exc:
                raise InvalidBatch(f"{key} is not valid base64: {exc}") from exc
        if key in ("data_hex", "hex"):
            if not isinstance(value, str):
                raise InvalidBatch(f"{key} must be a hex string")
            try:
                return bytes.fromhex(value), True
            except ValueError as exc:
                raise InvalidBatch(f"{key} is not valid hex: {exc}") from exc
        return _decode_data_value(value), True
    return None, False


def normalize_changes(changes: Any) -> list[TileChange]:
    """Normalize the many accepted batch shapes into validated TileChange list.

    Accepted inputs: a ``TileChange`` list, a list of dicts, a single
    TileChange/dict, or a dict wrapping ``changes``/``tiles``/``items``/
    ``batch``/``corrections``.  Each coordinate may appear at most once.
    """
    if changes is None:
        raise InvalidBatch("commit requires a non-empty batch")

    if isinstance(changes, TileChange):
        items = [changes]
    elif isinstance(changes, dict):
        for key in ("changes", "tiles", "items", "batch", "corrections", "patches"):
            if key in changes and isinstance(changes[key], (list, tuple)):
                items = list(changes[key])
                break
        else:
            if all(k in changes for k in ("z", "x", "y")) or any(
                k in changes for k in ("zxy", "coord", "xyz", "tile")
            ):
                items = [changes]
            else:
                raise InvalidBatch(
                    "batch object has no change list (expected 'changes' or a z/x/y item)"
                )
    elif isinstance(changes, (list, tuple)):
        items = list(changes)
    else:
        raise InvalidBatch("changes must be a list, tuple or mapping")

    if not items:
        raise InvalidBatch("batch must contain at least one coordinate change")

    normalized: list[TileChange] = []
    seen: set[int] = set()
    for index, item in enumerate(items):
        if isinstance(item, TileChange):
            change = item
        elif isinstance(item, dict):
            z, x, y = _coord_from_mapping(item)
            action = item.get("action", item.get("op", item.get("type", item.get("operation"))))
            data, data_present = _extract_data(item)
            if isinstance(action, str):
                word = action.strip().lower()
                if word in _PUT_WORDS:
                    op = "put"
                elif word in _REMOVE_WORDS:
                    op = "remove"
                else:
                    raise InvalidBatch(f"item {index}: unknown action {action!r}")
            elif action is None:
                op = "put" if data_present else "remove"
            else:
                raise InvalidBatch(f"item {index}: action must be a string")

            digest = item.get("sha256", item.get("digest", item.get("expected_sha256")))
            if digest is not None and not isinstance(digest, str):
                raise InvalidBatch(f"item {index}: sha256 must be a hex string")
            if isinstance(digest, str):
                digest = digest.strip().lower()
                if digest.startswith("sha256:"):
                    digest = digest[len("sha256:"):]
                if len(digest) != 64:
                    raise InvalidBatch(f"item {index}: sha256 must be 64 hex characters")
                try:
                    int(digest, 16)
                except ValueError as exc:
                    raise InvalidBatch(f"item {index}: sha256 is not hexadecimal") from exc

            if op == "put":
                if not data_present:
                    raise InvalidBatch(
                        f"item {index} ({z}/{x}/{y}): put/replace requires tile bytes"
                    )
                if digest is not None:
                    actual = hashlib.sha256(data).hexdigest()
                    if actual != digest:
                        raise InvalidBatch(
                            f"item {index} ({z}/{x}/{y}): provided tile bytes do not match "
                            f"sha256 {digest} (actual {actual})"
                        )
            elif op == "remove":
                if data_present:
                    raise InvalidBatch(
                        f"item {index} ({z}/{x}/{y}): remove must not carry tile bytes"
                    )
            change = TileChange(z=z, x=x, y=y, op=op, data=data, sha256=digest)
        else:
            raise InvalidBatch(f"item {index} is not a change object")

        tile_id = zxy_to_tileid(change.z, change.x, change.y)
        if tile_id in seen:
            raise InvalidBatch(
                f"coordinate {change.z}/{change.x}/{change.y} appears more than once in one batch"
            )
        seen.add(tile_id)
        normalized.append(change)

    return normalized


# ---------------------------------------------------------------------------
# snapshot
# ---------------------------------------------------------------------------


class Snapshot:
    """A read-only, stable view of one committed workspace version.

    Instances are created by :meth:`TileWorkspace.open_snapshot` (or returned
    by the HTTP client wrapper).  A snapshot keeps its version's overlay map
    for its whole lifetime and lazily keeps open file descriptors to the
    pinned blob bodies, so compaction and later commits cannot change what it
    serves.
    """

    def __init__(self, workspace: "TileWorkspace", snapshot_id: str, version: int,
                 view: dict[int, dict[str, Any]]):
        self._ws = workspace
        self.id = snapshot_id
        self.version = version
        self._view = view
        self._closed = False
        self._fd_lock = threading.Lock()
        self._fds: dict[str, int] = {}

    # -- lifecycle -----------------------------------------------------
    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._fd_lock:
            for fd in self._fds.values():
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._fds.clear()
        self._ws._close_snapshot(self)

    def __enter__(self) -> "Snapshot":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"<Snapshot id={self.id} version={self.version} closed={self._closed}>"

    # -- reads ---------------------------------------------------------
    def _entry_for(self, z: int, x: int, y: int) -> Optional[dict[str, Any]]:
        if self._closed:
            raise SnapshotClosed(f"snapshot {self.id} (version {self.version}) is closed")
        try:
            tile_id = zxy_to_tileid(z, x, y)
        except (ValueError, OverflowError) as exc:
            raise InvalidCoordinate(f"invalid XYZ coordinate {z}/{x}/{y}: {exc}") from exc
        return self._view.get(tile_id)

    def get_tile(self, z: int, x: int, y: int) -> Optional[bytes]:
        """Return the exact stored tile bytes at this snapshot's version.

        Returns ``None`` when the coordinate is absent from the base and was
        not added, or was explicitly removed at or before this version.
        """
        entry = self._entry_for(z, x, y)
        if entry is None:
            return self._ws._read_base_xyz(z, x, y)
        if entry["op"] == "remove":
            return None
        return self._read_blob(entry)

    def read_tile(self, z: int, x: int, y: int) -> Optional[bytes]:
        return self.get_tile(z, x, y)

    def tile(self, z: int, x: int, y: int) -> Optional[bytes]:
        return self.get_tile(z, x, y)

    def get(self, z: int, x: int, y: int) -> Optional[bytes]:
        return self.get_tile(z, x, y)

    def has_tile(self, z: int, x: int, y: int) -> bool:
        return self.get_tile(z, x, y) is not None

    def _read_blob(self, entry: dict[str, Any]) -> bytes:
        rel = entry["blob"]
        length = int(entry.get("length") or 0)
        with self._fd_lock:
            fd = self._fds.get(rel)
            if fd is None:
                path = os.path.join(self._ws.root, rel)
                fd = os.open(path, os.O_RDONLY)
                self._fds[rel] = fd
            if length <= 0:
                length = os.fstat(fd).st_size
            data = os.pread(fd, length, 0)
        if len(data) != length:
            raise WorkspaceError(
                f"snapshot {self.id}: blob {rel} is truncated "
                f"(wanted {length}, got {len(data)})"
            )
        return data

    def info(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.id,
            "version": self.version,
            "closed": self._closed,
            "overlay_coordinates": len(self._view),
            "pinned_blobs": sorted({e["blob"] for e in self._view.values() if e["op"] == "put"}),
        }


# HTTP client side snapshot handle (remote server owns the real pin)
class RemoteSnapshot:
    def __init__(self, client: "WorkspaceClient", snapshot_id: str, version: int):
        self._client = client
        self.id = snapshot_id
        self.version = version
        self._closed = False

    def get_tile(self, z: int, x: int, y: int) -> Optional[bytes]:
        if self._closed:
            raise SnapshotClosed(f"snapshot {self.id} is closed")
        return self._client.get_snapshot_tile(self.id, z, x, y)

    read_tile = tile = get = get_tile

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._client.close_snapshot(self.id)

    def __enter__(self) -> "RemoteSnapshot":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# ---------------------------------------------------------------------------
# compaction job
# ---------------------------------------------------------------------------


class CompactionJob:
    def __init__(self, workspace: "TileWorkspace", job_id: str, checkpoint: int):
        self.id = job_id
        self.checkpoint = checkpoint
        self.status = "running"
        self.started_at = _utc_now_iso()
        self.finished_at: Optional[str] = None
        self.report: Optional[dict[str, Any]] = None
        self.error: Optional[str] = None
        self._event = threading.Event()

    def wait(self, timeout: Optional[float] = None) -> dict[str, Any]:
        self._event.wait(timeout)
        if self.error is not None:
            raise WorkspaceError(self.error)
        return self.report or {}

    def result(self, timeout: Optional[float] = None) -> dict[str, Any]:
        return self.wait(timeout)

    def _finish(self, report: dict[str, Any]) -> None:
        self.report = report
        self.status = "done"
        self.finished_at = _utc_now_iso()
        self._event.set()

    def _fail(self, exc: BaseException) -> None:
        self.error = f"{type(exc).__name__}: {exc}"
        self.status = "error"
        self.finished_at = _utc_now_iso()
        self._event.set()

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.id,
            "kind": "compaction",
            "checkpoint": self.checkpoint,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "report": self.report,
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# workspace
# ---------------------------------------------------------------------------


class TileWorkspace:
    """A reopenable local tile editing workspace.

    Use :meth:`open` (or :func:`open_workspace`) to attach to an existing
    workspace or create one for a fixed base PMTiles archive.  One instance is
    the manager for the workspace directory; a ``flock`` on ``<root>/lock``
    ensures only one manager process owns a directory at a time.
    """

    VERSIONS_DIR = "versions"
    BLOBS_DIR = "blobs"
    CHECKPOINTS_DIR = "checkpoints"
    TMP_DIR = "tmp"
    LOCK_NAME = "lock"
    WORKSPACE_FILE = "workspace.json"
    STATE_FILE = "state.json"

    def __init__(
        self,
        base: "str | os.PathLike[str] | _BaseArchive",
        root: "str | os.PathLike[str] | None" = None,
        *,
        create: bool = True,
    ):
        # Supported construction forms:
        #   TileWorkspace.open(base_path, root_dir)      (canonical)
        #   TileWorkspace(base_path, root_dir)          (base-first, like
        #                                                pmtiles.patch)
        #   TileWorkspace(root_dir, base_archive)       (internal)
        if isinstance(base, _BaseArchive):
            if not isinstance(root, (str, os.PathLike)):
                raise TypeError("internal construction needs (root_dir, _BaseArchive)")
            base_archive = base
            root_path = os.fspath(root)
            auto_open = False
        elif isinstance(root, _BaseArchive):
            base_archive = root
            root_path = os.fspath(base)
            auto_open = False
        else:
            if root is None:
                raise TypeError("TileWorkspace(base_path, root_dir) needs both arguments")
            base_archive = _BaseArchive(os.fspath(base))
            root_path = os.fspath(root)
            auto_open = True

        self.root = os.path.abspath(root_path)
        self.base = base_archive
        self._lock = threading.RLock()
        self._lock_fd: Optional[int] = None
        self._closed = False
        self._opened = False

        self._head = 0
        self._checkpoint: Optional[int] = None
        self._version_cache: dict[int, dict[str, Any]] = {}
        self._checkpoint_cache: dict[int, dict[str, Any]] = {}
        self._snapshots: dict[str, Snapshot] = {}
        self._snapshot_pins: dict[str, set[str]] = {}
        self._jobs: dict[str, CompactionJob] = {}
        self._jobs_lock = threading.Lock()

        for sub in (
            self.VERSIONS_DIR, self.BLOBS_DIR, self.CHECKPOINTS_DIR, self.TMP_DIR,
        ):
            os.makedirs(os.path.join(self.root, sub), exist_ok=True)

        if auto_open:
            self._finish_open(create=create)

    # ------------------------------------------------------------------ open
    def _finish_open(self, *, create: bool = True) -> "TileWorkspace":
        os.makedirs(self.root, exist_ok=True)
        if not create and not os.path.exists(os.path.join(self.root, self.WORKSPACE_FILE)):
            self.close()
            raise WorkspaceOpenError(f"workspace does not exist at {self.root}")
        try:
            self._acquire_lock()
            self._bootstrap_or_verify()
            self._recover()
            self._opened = True
        except BaseException:
            self.close()
            raise
        return self

    @classmethod
    def open(cls, base: str, root: str, *, create: bool = True) -> "TileWorkspace":
        """Open (or create) the workspace at ``root`` bound to ``base``.

        ``base`` is the path of the fixed PMTiles v3 basemap and is never
        modified.  Raises :class:`WorkspaceLocked` if another live process
        already owns the workspace.
        """
        return cls(base, root, create=create)

    @classmethod
    def open_workspace(cls, base: str, root: str, *, create: bool = True) -> "TileWorkspace":
        return cls.open(base, root, create=create)

    @classmethod
    def create(cls, base: str, root: str) -> "TileWorkspace":
        return cls.open(base, root, create=True)

    def _acquire_lock(self) -> None:
        lock_path = os.path.join(self.root, self.LOCK_NAME)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                os.close(fd)
                raise WorkspaceLocked(
                    f"workspace {self.root} is already managed by another process"
                ) from exc
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            os.fsync(fd)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        self._lock_fd = fd

    def _bootstrap_or_verify(self) -> None:
        identity_path = os.path.join(self.root, self.WORKSPACE_FILE)
        descriptor = self.base.descriptor()
        if os.path.exists(identity_path):
            identity = _read_json(identity_path)
            if identity.get("format") != FORMAT_WORKSPACE:
                raise WorkspaceOpenError(
                    f"{identity_path} is not a {FORMAT_WORKSPACE} workspace identity"
                )
            old_base = identity.get("base", {})
            if old_base.get("sha256") != descriptor["sha256"] or \
                    old_base.get("size") != descriptor["size"]:
                raise WorkspaceOpenError(
                    "workspace is bound to a different base archive "
                    f"(recorded sha256={old_base.get('sha256')}, "
                    f"actual sha256={descriptor['sha256']}); the basemap is fixed"
                )
            if old_base.get("tile_type_value") != descriptor["tile_type_value"] or \
                    old_base.get("tile_compression_value") != descriptor[
                        "tile_compression_value"
                    ]:
                raise WorkspaceOpenError("base tile type/compression does not match workspace")
            self.identity = identity
        else:
            identity = {
                "format": FORMAT_WORKSPACE,
                "created_at": _utc_now_iso(),
                "root": self.root,
                "base": descriptor,
            }
            _atomic_write_json(identity_path, identity)
            self.identity = identity
            self._write_state(head=0, checkpoint=None)

    # -------------------------------------------------------------- recovery
    def _recover(self) -> None:
        with self._lock:
            self._cleanup_temp_files()

            records = self._scan_version_records()
            self._version_cache.update(records)

            state: dict[str, Any] = {}
            state_path = os.path.join(self.root, self.STATE_FILE)
            if os.path.exists(state_path):
                try:
                    loaded = _read_json(state_path)
                    if isinstance(loaded, dict):
                        state = loaded
                except Exception:
                    state = {}

            # The persisted retention start is the anchor of the retained
            # history.  Fall back to the newest checkpoint manifest on disk
            # (a crash can in principle leave the pointer write behind the
            # manifest; the manifest itself is atomically published first).
            checkpoint = state.get("checkpoint")
            if checkpoint is None:
                cp_dir = os.path.join(self.root, self.CHECKPOINTS_DIR)
                cp_files = [
                    int(name[1:-5])
                    for name in os.listdir(cp_dir)
                    if name.startswith("c") and name.endswith(".json") and name[1:-5].isdigit()
                ] if os.path.isdir(cp_dir) else []
                if cp_files:
                    checkpoint = max(cp_files)
            checkpoint = int(checkpoint) if checkpoint is not None else None

            max_record = max(records) if records else 0

            if checkpoint is not None:
                if checkpoint > max_record:
                    raise WorkspaceOpenError(
                        f"persisted retention start {checkpoint} has no version records "
                        f"(newest is {max_record})"
                    )
                cp_path = self._checkpoint_path(checkpoint)
                if not os.path.exists(cp_path):
                    raise WorkspaceOpenError(
                        f"retention start {checkpoint} has no checkpoint manifest {cp_path}"
                    )
                # Version records are the source of truth: the state pointer
                # can lag by one commit if death hit between the version rename
                # and the state write.  The retained chain is anchored at the
                # checkpoint (version 0 is the implicit base, with no record).
                head = max_record
                first_record = max(checkpoint, 1)
                missing = [n for n in range(first_record, head + 1) if n not in records]
                if missing:
                    raise WorkspaceOpenError(
                        f"retained version chain is incomplete around checkpoint "
                        f"{checkpoint}; missing {missing[:5]}"
                    )
                self._head = head
                self._checkpoint = checkpoint
                self._checkpoint_cache[checkpoint] = _read_json(cp_path)
                # Finish any compaction interrupted by a crash: remove leftover
                # pre-checkpoint records and garbage-collect orphan blobs.
                self._gc_locked()
            else:
                # No retention: the chain must be contiguous from version 1.
                head = 0
                while head + 1 in records:
                    head += 1
                extra = [n for n in records if n > head]
                if extra:
                    raise WorkspaceOpenError(
                        f"version chain has a gap after {head}; missing versions {sorted(extra)[:5]}"
                    )
                self._head = head

            # Reconcile the state pointer with recovered truth.
            self._write_state(head=self._head, checkpoint=self._checkpoint)

    def _cleanup_temp_files(self) -> int:
        removed = 0
        for dirpath, dirnames, filenames in os.walk(self.root):
            for name in filenames:
                if _is_temp_name(name):
                    try:
                        os.unlink(os.path.join(dirpath, name))
                        removed += 1
                    except OSError:
                        pass
        return removed

    def _scan_version_records(self) -> dict[int, dict[str, Any]]:
        directory = os.path.join(self.root, self.VERSIONS_DIR)
        records: dict[int, dict[str, Any]] = {}
        for name in os.listdir(directory):
            if not name.startswith("v") or not name.endswith(".json"):
                continue
            try:
                version = int(name[1:-5])
            except ValueError:
                continue
            path = os.path.join(directory, name)
            try:
                record = _read_json(path)
            except Exception as exc:
                raise WorkspaceOpenError(f"version record {name} is unreadable: {exc}") from exc
            if record.get("format") != FORMAT_VERSION or int(record.get("version", -1)) != version:
                raise WorkspaceOpenError(f"version record {name} has an inconsistent header")
            records[version] = record
        return records

    # ------------------------------------------------------------- paths etc
    def _version_path(self, version: int) -> str:
        return os.path.join(self.root, self.VERSIONS_DIR, f"v{version:012d}.json")

    def _checkpoint_path(self, version: int) -> str:
        return os.path.join(self.root, self.CHECKPOINTS_DIR, f"c{version:012d}.json")

    def _blob_path(self, rel: str) -> str:
        return os.path.join(self.root, rel)

    def _write_state(self, *, head: int, checkpoint: Optional[int]) -> None:
        state = {
            "format": FORMAT_STATE,
            "head": head,
            "checkpoint": checkpoint,
            "updated_at": _utc_now_iso(),
        }
        _atomic_write_json(os.path.join(self.root, self.STATE_FILE), state)

    # ------------------------------------------------------------ properties
    @property
    def head_version(self) -> int:
        with self._lock:
            return self._head

    @property
    def version(self) -> int:
        return self.head_version

    @property
    def head(self) -> int:
        return self.head_version

    @property
    def checkpoint_version(self) -> Optional[int]:
        with self._lock:
            return self._checkpoint

    @property
    def retention_start(self) -> Optional[int]:
        return self.checkpoint_version

    @property
    def closed(self) -> bool:
        return self._closed

    def info(self) -> dict[str, Any]:
        with self._lock:
            base = self.base.descriptor()
            return {
                "format": FORMAT_WORKSPACE,
                "root": self.root,
                "head_version": self._head,
                "current_version": self._head,
                "checkpoint_version": self._checkpoint,
                "retention_start": self._checkpoint,
                "open_snapshots": len(self._snapshots),
                "active_jobs": sum(
                    1 for j in self._jobs.values() if j.status == "running"
                ),
                "base": {k: v for k, v in base.items() if k != "metadata"},
                "base_metadata": base.get("metadata", {}),
                "versions": self.list_versions_locked(),
            }

    def list_versions(self) -> list[int]:
        with self._lock:
            return self.list_versions_locked()

    def list_versions_locked(self) -> list[int]:
        return sorted(self._version_cache.keys()) if self._version_cache else \
            sorted(self._scan_version_records().keys())

    def version_info(self, version: int) -> dict[str, Any]:
        with self._lock:
            record = self._get_version_record_locked(version)
            return {
                "version": record["version"],
                "parent": record.get("parent"),
                "created_at": record.get("created_at"),
                "batch_id": record.get("batch_id"),
                "changes": [
                    {
                        "z": c["z"], "x": c["x"], "y": c["y"],
                        "tile_id": c["tile_id"], "op": c["op"],
                        "sha256": c.get("sha256"),
                        "length": c.get("length"),
                    }
                    for c in record["changes"]
                ],
            }

    # ------------------------------------------------------------- base reads
    def _read_base_xyz(self, z: int, x: int, y: int) -> Optional[bytes]:
        try:
            return self.base.read_xyz(z, x, y)
        except WorkspaceError:
            raise
        except (ValueError, OverflowError) as exc:
            raise InvalidCoordinate(f"invalid XYZ coordinate {z}/{x}/{y}: {exc}") from exc

    def _read_blob_entry(self, entry: dict[str, Any]) -> bytes:
        path = self._blob_path(entry["blob"])
        length = int(entry.get("length") or 0)
        with open(path, "rb") as fh:
            data = fh.read(length) if length else fh.read()
        if length and len(data) != length:
            raise WorkspaceError(f"blob {entry['blob']} is truncated")
        return data

    # --------------------------------------------------------------- commit
    def commit(self, changes: Any, *, message: Optional[str] = None) -> int:
        """Commit one atomic batch and return the new monotonic version.

        ``changes`` is any shape accepted by :func:`normalize_changes`.
        The whole batch is validated before any byte is persisted; a failure
        raises :class:`InvalidBatch` and leaves the head version unchanged.
        """
        if self._closed:
            raise WorkspaceClosed("workspace is closed")
        normalized = normalize_changes(changes)

        with self._lock:
            if self._closed:
                raise WorkspaceClosed("workspace is closed")
            version = self._head + 1
            batch_id = uuid.uuid4().hex
            now = _utc_now_iso()
            record_changes: list[dict[str, Any]] = []

            # Phase 1+2: persist every new blob (temp -> rename -> fsync).
            for change in normalized:
                tile_id = zxy_to_tileid(change.z, change.x, change.y)
                if change.op == "remove":
                    record_changes.append({
                        "z": change.z, "x": change.x, "y": change.y,
                        "tile_id": tile_id, "op": "remove",
                    })
                    continue

                data = change.data or b""
                digest = hashlib.sha256(data).hexdigest()
                rel = f"{self.BLOBS_DIR}/{digest[:2]}/{digest}.tile"
                final_path = self._blob_path(rel)
                if not os.path.exists(final_path):
                    shard = os.path.dirname(final_path)
                    os.makedirs(shard, exist_ok=True)
                    fd, tmp_path = tempfile.mkstemp(
                        prefix=f".{digest[:12]}-", suffix=".tmp", dir=shard
                    )
                    try:
                        view = memoryview(data)
                        while len(view):
                            written = os.write(fd, view)
                            if written <= 0:
                                raise OSError("short write while persisting tile blob")
                            view = view[written:]
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                    try:
                        os.chmod(tmp_path, 0o644)
                        os.replace(tmp_path, final_path)
                        _fsync_directory(shard)
                    except BaseException:
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                        raise
                record_changes.append({
                    "z": change.z, "x": change.x, "y": change.y,
                    "tile_id": tile_id, "op": "put",
                    "sha256": digest, "length": len(data), "blob": rel,
                })

            # Phase 3: immutable version record (atomic).
            record = {
                "format": FORMAT_VERSION,
                "version": version,
                "parent": self._head,
                "batch_id": batch_id,
                "message": message,
                "created_at": now,
                "changes": record_changes,
            }
            _atomic_write_json(self._version_path(version), record)
            self._version_cache[version] = record

            # Phase 4: durable head pointer.  The version file is the source
            # of truth; this pointer is a fast/redundant commit marker.
            self._head = version
            self._write_state(head=version, checkpoint=self._checkpoint)
            return version

    # friendly single-coordinate conveniences
    def put_tile(self, z: int, x: int, y: int, data: bytes,
                 *, sha256: Optional[str] = None) -> int:
        return self.commit([TileChange(z, x, y, op="put", data=bytes(data), sha256=sha256)])

    def add_tile(self, z: int, x: int, y: int, data: bytes) -> int:
        return self.put_tile(z, x, y, data)

    def replace_tile(self, z: int, x: int, y: int, data: bytes) -> int:
        return self.put_tile(z, x, y, data)

    def remove_tile(self, z: int, x: int, y: int) -> int:
        return self.commit([TileChange(z, x, y, op="remove")])

    # ------------------------------------------------------------- reading
    def _get_version_record_locked(self, version: int) -> dict[str, Any]:
        if version < 0:
            raise VersionNotFound(f"version {version} does not exist")
        if version > self._head:
            raise VersionNotFound(
                f"version {version} has not been committed (head is {self._head})"
            )
        if self._checkpoint is not None and version < self._checkpoint:
            raise VersionExpired(
                f"version {version} is older than retention start {self._checkpoint}; "
                "it has been compacted and can no longer be opened as a new snapshot"
            )
        record = self._version_cache.get(version)
        if record is None:
            path = self._version_path(version)
            if not os.path.exists(path):
                raise VersionNotFound(f"version {version} record is missing")
            record = _read_json(path)
            self._version_cache[version] = record
        return record

    def _view_at_locked(self, version: int) -> dict[int, dict[str, Any]]:
        """Fold the overlay effective at ``version`` (caller holds lock)."""
        if version < 0 or version > self._head:
            raise VersionNotFound(f"version {version} has not been committed")
        if self._checkpoint is not None and version < self._checkpoint:
            raise VersionExpired(
                f"version {version} is older than retention start {self._checkpoint}; "
                "new snapshots of it are expired"
            )
        if version == 0:
            return {}

        view: dict[int, dict[str, Any]] = {}
        start = 1
        if self._checkpoint is not None and version >= self._checkpoint:
            cp = self._checkpoint_cache.get(self._checkpoint)
            if cp is None:
                cp = _read_json(self._checkpoint_path(self._checkpoint))
                self._checkpoint_cache[self._checkpoint] = cp
            for key, entry in cp.get("entries", {}).items():
                view[int(key)] = dict(entry)
            start = self._checkpoint + 1

        for number in range(start, version + 1):
            record = self._get_version_record_locked(number)
            for change in record["changes"]:
                tile_id = int(change["tile_id"])
                if change["op"] == "remove":
                    view[tile_id] = {
                        "op": "remove", "tile_id": tile_id,
                        "z": change["z"], "x": change["x"], "y": change["y"],
                    }
                else:
                    view[tile_id] = dict(change)
        return view

    def get_tile(self, version: int, z: int, x: int, y: int) -> Optional[bytes]:
        """Read the stored tile bytes at an arbitrary committed version.

        Unmodified coordinates come from the base; removed coordinates and
        coordinates absent everywhere return ``None``.
        """
        if self._closed:
            raise WorkspaceClosed("workspace is closed")
        with self._lock:
            view = self._view_at_locked(version)
            try:
                tile_id = zxy_to_tileid(z, x, y)
            except (ValueError, OverflowError) as exc:
                raise InvalidCoordinate(
                    f"invalid XYZ coordinate {z}/{x}/{y}: {exc}"
                ) from exc
            entry = view.get(tile_id)
            if entry is None:
                return self._read_base_xyz(z, x, y)
            if entry["op"] == "remove":
                return None
            return self._read_blob_entry(entry)

    def read_tile_at(self, version: int, z: int, x: int, y: int) -> Optional[bytes]:
        return self.get_tile(version, z, x, y)

    def tile_at(self, version: int, z: int, x: int, y: int) -> Optional[bytes]:
        return self.get_tile(version, z, x, y)

    # ------------------------------------------------------------ snapshots
    def open_snapshot(self, version: Optional[int] = None) -> Snapshot:
        """Open a read-only snapshot pinned to ``version`` (default: head)."""
        if self._closed:
            raise WorkspaceClosed("workspace is closed")
        with self._lock:
            if self._closed:
                raise WorkspaceClosed("workspace is closed")
            if version is None:
                version = self._head
            version = int(version)
            view = self._view_at_locked(version)
            snapshot_id = "snap-" + uuid.uuid4().hex
            snapshot = Snapshot(self, snapshot_id, version, view)
            pins = {
                entry["blob"]
                for entry in view.values()
                if entry.get("op") == "put" and entry.get("blob")
            }
            self._snapshots[snapshot_id] = snapshot
            self._snapshot_pins[snapshot_id] = pins
            return snapshot

    def snapshot(self, version: Optional[int] = None) -> Snapshot:
        return self.open_snapshot(version)

    def open_readonly_snapshot(self, version: Optional[int] = None) -> Snapshot:
        return self.open_snapshot(version)

    def _close_snapshot(self, snapshot: Snapshot) -> None:
        with self._lock:
            self._snapshots.pop(snapshot.id, None)
            self._snapshot_pins.pop(snapshot.id, None)

    def snapshot_info(self, snapshot_id: str) -> dict[str, Any]:
        with self._lock:
            snap = self._snapshots.get(snapshot_id)
            if snap is None:
                raise VersionNotFound(f"no open snapshot {snapshot_id}")
            return snap.info()

    def list_snapshots(self) -> list[dict[str, Any]]:
        with self._lock:
            return [s.info() for s in self._snapshots.values()]

    # ----------------------------------------------------------- retention
    def set_retention_start(
        self, version: int, *, strict: bool = False
    ) -> dict[str, Any]:
        """Designate a committed version as the retention start.

        The start is monotonic: moving it earlier is rejected with
        :class:`RetentionRegression` when ``strict=True``; otherwise the call
        is a no-op returning ``advanced=False`` and the current start.

        The checkpoint manifest and pointer are persisted atomically and
        fsynced before this method returns, so a later process crash still
        sees the confirmed start.
        """
        if self._closed:
            raise WorkspaceClosed("workspace is closed")
        version = int(version)
        with self._lock:
            if version < 0 or version > self._head:
                raise VersionNotFound(
                    f"retention start must be a committed version in [0, {self._head}]"
                )
            if self._checkpoint is not None and version < self._checkpoint:
                if strict:
                    raise RetentionRegression(
                        f"retention start cannot move backwards from {self._checkpoint} "
                        f"to {version}"
                    )
                return {
                    "checkpoint": self._checkpoint,
                    "requested": version,
                    "advanced": False,
                    "reason": "retention start is monotonic and already at "
                              f"{self._checkpoint}",
                }

            view = self._view_at_locked(version)
            manifest = {
                "format": FORMAT_CHECKPOINT,
                "version": version,
                "created_at": _utc_now_iso(),
                "entries": {
                    str(tile_id): entry for tile_id, entry in sorted(view.items())
                },
            }
            _atomic_write_json(self._checkpoint_path(version), manifest)
            self._checkpoint_cache[version] = manifest
            self._checkpoint = version
            self._write_state(head=self._head, checkpoint=version)
            return {
                "checkpoint": version,
                "requested": version,
                "advanced": True,
                "overlay_coordinates": len(view),
                "manifest": os.path.relpath(
                    self._checkpoint_path(version), self.root
                ),
            }

    def set_checkpoint(self, version: int, *, strict: bool = False) -> dict[str, Any]:
        return self.set_retention_start(version, strict=strict)

    def pin_version(self, version: int) -> dict[str, Any]:
        return self.set_retention_start(version)

    def mark_retention(self, version: int) -> dict[str, Any]:
        return self.set_retention_start(version)

    # ----------------------------------------------------------- compaction
    def start_compaction(self, checkpoint: Optional[int] = None) -> CompactionJob:
        """Persist the retention start (if given) and run GC in a background
        daemon thread.  Commits and snapshot reads continue concurrently."""
        if self._closed:
            raise WorkspaceClosed("workspace is closed")
        if checkpoint is not None:
            self.set_retention_start(checkpoint)
        with self._lock:
            if self._checkpoint is None:
                raise WorkspaceError(
                    "compaction requires a retention start: call "
                    "set_retention_start(version) first or pass checkpoint="
                )
            cp = self._checkpoint
            job_id = "job-" + uuid.uuid4().hex
            job = CompactionJob(self, job_id, cp)
            with self._jobs_lock:
                self._jobs[job_id] = job

        thread = threading.Thread(
            target=self._run_compaction_job, args=(job,), name="pmtiles-ws-compact",
            daemon=True,
        )
        thread.start()
        return job

    def compact(
        self,
        checkpoint: Optional[int] = None,
        *,
        wait: bool = True,
    ) -> dict[str, Any] | CompactionJob:
        """Run online history compaction (synchronously by default).

        With ``wait=False`` this is equivalent to :meth:`start_compaction`.
        """
        if not wait:
            return self.start_compaction(checkpoint)
        if checkpoint is not None:
            self.set_retention_start(checkpoint)
        if self._checkpoint is None:
            raise WorkspaceError(
                "compaction requires a retention start; pass checkpoint=<version>"
            )
        return self._gc()

    compact_history = compact
    gc = compact
    prune = compact
    organize = compact

    def compaction_status(self, job_id: str) -> dict[str, Any]:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise VersionNotFound(f"no compaction job {job_id}")
        return job.to_dict()

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._jobs_lock:
            return [j.to_dict() for j in self._jobs.values()]

    def _run_compaction_job(self, job: CompactionJob) -> None:
        try:
            report = self._gc()
            job._finish(report)
        except BaseException as exc:  # surface to waiter / status
            job._fail(exc)

    def _gc(self) -> dict[str, Any]:
        with self._lock:
            return self._gc_locked()

    def _gc_locked(self) -> dict[str, Any]:
        """Delete history older than the checkpoint and unreferenced blobs.

        Must be called with ``self._lock`` held (RLock re-entry is fine).
        """
        started = time.monotonic()
        cp = self._checkpoint
        if cp is None:
            return {
                "checkpoint": None,
                "deleted_versions": 0,
                "deleted_checkpoints": 0,
                "deleted_blobs": 0,
                "reclaimed_bytes": 0,
                "live_blob_bytes": self._blob_bytes_locked(),
                "elapsed_seconds": 0.0,
            }

        head = self._head

        # Make sure the checkpoint manifest is on disk (it normally is).
        cp_manifest = self._checkpoint_cache.get(cp)
        if cp_manifest is None:
            cp_manifest = _read_json(self._checkpoint_path(cp))
            self._checkpoint_cache[cp] = cp_manifest

        # 1) Remove version records strictly older than the checkpoint.
        versions_dir = os.path.join(self.root, self.VERSIONS_DIR)
        deleted_versions = 0
        for name in os.listdir(versions_dir):
            if not (name.startswith("v") and name.endswith(".json")):
                continue
            try:
                number = int(name[1:-5])
            except ValueError:
                continue
            if number < cp:
                try:
                    os.unlink(os.path.join(versions_dir, name))
                    deleted_versions += 1
                    self._version_cache.pop(number, None)
                except FileNotFoundError:
                    pass
        if deleted_versions:
            _fsync_directory(versions_dir)

        # 2) Remove superseded checkpoint manifests (older starts).
        cp_dir = os.path.join(self.root, self.CHECKPOINTS_DIR)
        deleted_checkpoints = 0
        for name in os.listdir(cp_dir):
            if not (name.startswith("c") and name.endswith(".json")):
                continue
            try:
                number = int(name[1:-5])
            except ValueError:
                continue
            if number < cp:
                try:
                    os.unlink(os.path.join(cp_dir, name))
                    deleted_checkpoints += 1
                    self._checkpoint_cache.pop(number, None)
                except FileNotFoundError:
                    pass
        if deleted_checkpoints:
            _fsync_directory(cp_dir)

        # 3) Compute the live blob set.
        live: set[str] = set()
        for entry in cp_manifest.get("entries", {}).values():
            if entry.get("op") == "put" and entry.get("blob"):
                live.add(entry["blob"])
        for number in range(cp, head + 1):
            record = self._version_cache.get(number)
            if record is None:
                path = self._version_path(number)
                if not os.path.exists(path):
                    # Head chain was recovered; a missing retained record is
                    # only possible if cp/head bookkeeping is inconsistent.
                    continue
                record = _read_json(path)
                self._version_cache[number] = record
            for change in record["changes"]:
                if change.get("op") == "put" and change.get("blob"):
                    live.add(change["blob"])
        for pins in self._snapshot_pins.values():
            live.update(pins)

        # 4) Sweep blob store; everything not live is garbage.
        blobs_dir = os.path.join(self.root, self.BLOBS_DIR)
        deleted_blobs = 0
        reclaimed = 0
        for shard_name in os.listdir(blobs_dir):
            shard = os.path.join(blobs_dir, shard_name)
            if not os.path.isdir(shard):
                # stray file in blobs/ (e.g. temp misplaced)
                if _is_temp_name(shard_name):
                    try:
                        sz = os.lstat(shard).st_blocks * 512
                        os.unlink(shard)
                        deleted_blobs += 1
                        reclaimed += sz
                    except OSError:
                        pass
                continue
            for name in os.listdir(shard):
                path = os.path.join(shard, name)
                rel = f"{self.BLOBS_DIR}/{shard_name}/{name}"
                if _is_temp_name(name):
                    try:
                        reclaimed += os.lstat(path).st_blocks * 512
                        os.unlink(path)
                        deleted_blobs += 1
                    except OSError:
                        pass
                    continue
                if rel in live:
                    continue
                try:
                    size_blocks = os.lstat(path).st_blocks * 512
                    os.unlink(path)
                    deleted_blobs += 1
                    reclaimed += size_blocks
                except FileNotFoundError:
                    pass
            try:
                os.rmdir(shard)  # remove empty shard dirs
            except OSError:
                pass
        _fsync_directory(blobs_dir)

        # 5) Sweep general temp directory.
        tmp_dir = os.path.join(self.root, self.TMP_DIR)
        for name in os.listdir(tmp_dir):
            try:
                os.unlink(os.path.join(tmp_dir, name))
            except OSError:
                pass

        report = {
            "checkpoint": cp,
            "head": head,
            "deleted_versions": deleted_versions,
            "deleted_checkpoints": deleted_checkpoints,
            "deleted_blobs": deleted_blobs,
            "reclaimed_allocated_bytes": reclaimed,
            "live_blob_count": len(live),
            "live_blob_bytes": self._blob_bytes_for(live),
            "disk": measure_workspace_disk(self.root, [os.getpid()]),
            "elapsed_seconds": round(time.monotonic() - started, 6),
        }
        return report

    def _blob_bytes_locked(self) -> int:
        total = 0
        blobs_dir = os.path.join(self.root, self.BLOBS_DIR)
        if not os.path.isdir(blobs_dir):
            return 0
        for shard in os.listdir(blobs_dir):
            shard_path = os.path.join(blobs_dir, shard)
            if not os.path.isdir(shard_path):
                continue
            for name in os.listdir(shard_path):
                try:
                    total += os.lstat(os.path.join(shard_path, name)).st_blocks * 512
                except OSError:
                    pass
        return total

    def _blob_bytes_for(self, rels: set[str]) -> int:
        total = 0
        for rel in rels:
            try:
                total += os.lstat(self._blob_path(rel)).st_blocks * 512
            except OSError:
                pass
        return total

    def disk_usage(self) -> dict[str, int]:
        with self._lock:
            return measure_workspace_disk(self.root, [os.getpid()])

    # ------------------------------------------------------------- lifecycle
    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for snapshot in list(self._snapshots.values()):
                try:
                    snapshot.close()
                except Exception:
                    pass
            self._snapshots.clear()
            self._snapshot_pins.clear()
            if self._lock_fd is not None:
                try:
                    import fcntl

                    fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(self._lock_fd)
                except OSError:
                    pass
                self._lock_fd = None
            try:
                self.base.close()
            except Exception:
                pass

    def __enter__(self) -> "TileWorkspace":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __repr__(self) -> str:
        return (
            f"<TileWorkspace root={self.root!r} head={self._head} "
            f"checkpoint={self._checkpoint} closed={self._closed}>"
        )


# friendly module-level opener
def open_workspace(base: str, root: str) -> TileWorkspace:
    return TileWorkspace.open(base, root)


# vocabulary aliases for callers/tests that prefer other names
Workspace = TileWorkspace
TileEditWorkspace = TileWorkspace
LocalTileWorkspace = TileWorkspace
TileWorkspaceManager = TileWorkspace
ExpiredVersionError = VersionExpired
VersionExpiredError = VersionExpired
WorkspaceSnapshot = Snapshot
TileWorkspaceSnapshot = Snapshot


# ---------------------------------------------------------------------------
# HTTP service
# ---------------------------------------------------------------------------


class WorkspaceHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server owning one :class:`TileWorkspace`."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], workspace: TileWorkspace):
        self.workspace = workspace
        super().__init__(server_address, WorkspaceHTTPRequestHandler)


class WorkspaceHTTPRequestHandler(BaseHTTPRequestHandler):
    server_version = "PMTilesTileWorkspace/1.0"
    protocol_version = "HTTP/1.1"

    # quieter logs; override to inspect
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        if os.environ.get("PMTILES_WS_HTTP_LOG"):
            super().log_message(fmt, *args)

    # -- response helpers ----------------------------------------------
    def _send_json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _send_bytes(self, data: bytes, status: int = 200,
                    headers: Optional[dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:
            pass

    def _send_error(self, exc: WorkspaceError) -> None:
        self._send_json(
            {"error": {"code": exc.code, "message": str(exc)}},
            status=getattr(exc, "http_status", 500),
        )

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        if length > 512 * 1024 * 1024:
            raise InvalidBatch("request body too large")
        raw = self.rfile.read(length)
        try:
            doc = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise InvalidBatch(f"request body is not valid JSON: {exc}") from exc
        if not isinstance(doc, dict):
            raise InvalidBatch("request body must be a JSON object")
        return doc

    # -- routing -------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        try:
            self._route_get()
        except WorkspaceError as exc:
            self._send_error(exc)
        except Exception as exc:  # never let a handler crash the server
            self._send_json(
                {"error": {"code": "internal_error", "message": f"{type(exc).__name__}: {exc}"}},
                status=500,
            )

    def do_POST(self) -> None:  # noqa: N802
        try:
            self._route_post()
        except WorkspaceError as exc:
            self._send_error(exc)
        except Exception as exc:
            self._send_json(
                {"error": {"code": "internal_error", "message": f"{type(exc).__name__}: {exc}"}},
                status=500,
            )

    def do_DELETE(self) -> None:  # noqa: N802
        try:
            self._route_delete()
        except WorkspaceError as exc:
            self._send_error(exc)
        except Exception as exc:
            self._send_json(
                {"error": {"code": "internal_error", "message": f"{type(exc).__name__}: {exc}"}},
                status=500,
            )

    def _ws(self) -> TileWorkspace:
        return self.server.workspace  # type: ignore[attr-defined]

    def _route_get(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        ws = self._ws()

        if path == "/healthz" or path == "/health":
            self._send_json({"ok": True, "head": ws.head_version,
                             "checkpoint": ws.checkpoint_version})
            return
        if path == "/" or path == "/index.html":
            self._send_json({
                "service": "pmtiles-tile-workspace",
                "api": [
                    "GET  /api/v1/info",
                    "GET  /api/v1/versions",
                    "POST /api/v1/commit",
                    "POST /api/v1/snapshots",
                    "GET  /api/v1/snapshots/<id>/tile/<z>/<x>/<y>",
                    "DELETE /api/v1/snapshots/<id>",
                    "GET  /api/v1/tiles/<version>/<z>/<x>/<y>",
                    "POST /api/v1/admin/retention",
                    "POST /api/v1/admin/compact",
                    "GET  /api/v1/admin/jobs/<id>",
                    "GET  /api/v1/disk",
                ],
            })
            return
        if path == "/api/v1/info":
            self._send_json(ws.info())
            return
        if path == "/api/v1/versions":
            self._send_json({"versions": ws.list_versions(), "head": ws.head_version,
                            "checkpoint": ws.checkpoint_version})
            return
        if path == "/api/v1/disk":
            self._send_json(ws.disk_usage())
            return
        if path.startswith("/api/v1/admin/jobs/"):
            job_id = path[len("/api/v1/admin/jobs/"):]
            self._send_json(ws.compaction_status(job_id))
            return
        if path == "/api/v1/admin/jobs":
            self._send_json({"jobs": ws.list_jobs()})
            return

        parts = path.split("/")
        # /api/v1/tiles/<version>/<z>/<x>/<y>
        if len(parts) == 8 and parts[1] == "api" and parts[2] == "v1" and parts[3] == "tiles":
            version, z, x, y = (int(p) for p in parts[4:8])
            self._serve_version_tile(ws, version, z, x, y)
            return
        # /api/v1/snapshots/<id>/tile/<z>/<x>/<y>
        if len(parts) == 9 and parts[1] == "api" and parts[2] == "v1" and parts[3] == "snapshots" \
                and parts[5] == "tile":
            snap_id, z, x, y = parts[4], int(parts[6]), int(parts[7]), int(parts[8])
            self._serve_snapshot_tile(ws, snap_id, z, x, y)
            return
        # /api/v1/snapshots/<id>
        if len(parts) == 5 and parts[1] == "api" and parts[2] == "v1" and parts[3] == "snapshots":
            self._send_json(ws.snapshot_info(parts[4]))
            return
        raise VersionNotFound(f"unknown route: {path}")

    def _route_post(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        ws = self._ws()
        body = self._read_json_body()

        if path == "/api/v1/commit":
            changes = body.get("changes", body.get("tiles", body.get("items", body)))
            message = body.get("message")
            version = ws.commit(changes, message=message)
            self._send_json({"version": version, "head": ws.head_version,
                             "committed": len(normalize_changes(changes)) if not isinstance(
                                 changes, list) else len(changes)},
                            status=201)
            return
        if path == "/api/v1/snapshots":
            version = body.get("version", body.get("at", body.get("revision")))
            snap = ws.open_snapshot(None if version is None else int(version))
            self._send_json({"snapshot_id": snap.id, "version": snap.version}, status=201)
            return
        if path == "/api/v1/admin/retention":
            if "version" not in body:
                raise InvalidBatch("body must contain 'version'")
            strict = bool(body.get("strict", False))
            report = ws.set_retention_start(int(body["version"]), strict=strict)
            self._send_json(report)
            return
        if path == "/api/v1/admin/compact":
            checkpoint = body.get("checkpoint", body.get("version"))
            wait = bool(body.get("wait", body.get("synchronous", False)))
            if wait:
                report = ws.compact(None if checkpoint is None else int(checkpoint))
                self._send_json({"status": "done", "report": report})
            else:
                job = ws.start_compaction(None if checkpoint is None else int(checkpoint))
                self._send_json(job.to_dict(), status=202)
            return
        raise VersionNotFound(f"unknown route: {path}")

    def _route_delete(self) -> None:
        path = urlparse(self.path).path.rstrip("/")
        ws = self._ws()
        parts = path.split("/")
        if len(parts) == 5 and parts[1] == "api" and parts[2] == "v1" and parts[3] == "snapshots":
            snap_id = parts[4]
            with ws._lock:
                snap = ws._snapshots.get(snap_id)
            if snap is None:
                raise VersionNotFound(f"no open snapshot {snap_id}")
            snap.close()
            self._send_json({"snapshot_id": snap_id, "closed": True})
            return
        raise VersionNotFound(f"unknown route: {path}")

    def _serve_version_tile(self, ws: TileWorkspace, version: int, z: int, x: int, y: int) -> None:
        data = ws.get_tile(version, z, x, y)
        if data is None:
            self._send_json(
                {"error": {"code": "tile_missing",
                           "message": f"tile {z}/{x}/{y} is missing at version {version}"}},
                status=404,
            )
            return
        self._send_bytes(data, headers={
            "X-Tile-Z": str(z), "X-Tile-X": str(x), "X-Tile-Y": str(y),
            "X-Tile-Version": str(version),
            "X-Tile-Sha256": hashlib.sha256(data).hexdigest(),
        })

    def _serve_snapshot_tile(self, ws: TileWorkspace, snap_id: str, z: int, x: int, y: int) -> None:
        with ws._lock:
            snap = ws._snapshots.get(snap_id)
        if snap is None:
            raise VersionNotFound(f"no open snapshot {snap_id}")
        data = snap.get_tile(z, x, y)
        if data is None:
            self._send_json(
                {"error": {"code": "tile_missing",
                           "message": f"tile {z}/{x}/{y} is missing in snapshot {snap_id}"}},
                status=404,
            )
            return
        self._send_bytes(data, headers={
            "X-Tile-Z": str(z), "X-Tile-X": str(x), "X-Tile-Y": str(y),
            "X-Snapshot-Version": str(snap.version),
            "X-Tile-Sha256": hashlib.sha256(data).hexdigest(),
        })


# ---------------------------------------------------------------------------
# HTTP client (stdlib urllib; convenient for callers and verification)
# ---------------------------------------------------------------------------


class WorkspaceClient:
    """Minimal JSON/bytes client for :class:`WorkspaceHTTPServer`."""

    def __init__(self, base_url: str, timeout: float = 60.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, body: Any = None,
                 raw: bool = False) -> Any:
        import urllib.request
        import urllib.error

        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = resp.read()
                if raw:
                    return payload
                if not payload:
                    return None
                return json.loads(payload.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            try:
                doc = json.loads(payload.decode("utf-8"))
                err = doc.get("error", doc) if isinstance(doc, dict) else {}
                code = err.get("code", "http_error") if isinstance(err, dict) else "http_error"
                message = err.get("message", payload.decode("utf-8", "replace")) if isinstance(err, dict) else str(exc)
            except Exception:
                code, message = "http_error", payload.decode("utf-8", "replace")
            if raw and exc.code == 404 and code == "tile_missing":
                return None
            raise WorkspaceHTTPError(exc.code, code, message, payload) from exc

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/healthz")

    def info(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/info")

    def commit(self, changes: Any, message: Optional[str] = None) -> int:
        encoded = self._encode_changes(changes)
        doc = self._request("POST", "/api/v1/commit", {"changes": encoded, "message": message})
        return int(doc["version"])

    @staticmethod
    def _encode_changes(changes: Any) -> list[dict[str, Any]]:
        normalized = normalize_changes(changes)
        out = []
        for ch in normalized:
            item: dict[str, Any] = {"z": ch.z, "x": ch.x, "y": ch.y, "op": ch.op}
            if ch.op == "put":
                item["data_b64"] = base64.b64encode(ch.data or b"").decode("ascii")
                if ch.sha256:
                    item["sha256"] = ch.sha256
            out.append(item)
        return out

    def open_snapshot(self, version: Optional[int] = None) -> RemoteSnapshot:
        body: dict[str, Any] = {}
        if version is not None:
            body["version"] = version
        doc = self._request("POST", "/api/v1/snapshots", body)
        return RemoteSnapshot(self, doc["snapshot_id"], int(doc["version"]))

    def get_snapshot_tile(self, snapshot_id: str, z: int, x: int, y: int) -> Optional[bytes]:
        try:
            return self._request(
                "GET", f"/api/v1/snapshots/{snapshot_id}/tile/{z}/{x}/{y}", raw=True
            )
        except WorkspaceHTTPError as exc:
            if exc.http_status == 404 and exc.code == "tile_missing":
                return None
            raise

    def close_snapshot(self, snapshot_id: str) -> None:
        self._request("DELETE", f"/api/v1/snapshots/{snapshot_id}")

    def get_tile(self, version: int, z: int, x: int, y: int) -> Optional[bytes]:
        try:
            return self._request(
                "GET", f"/api/v1/tiles/{version}/{z}/{x}/{y}", raw=True
            )
        except WorkspaceHTTPError as exc:
            if exc.http_status == 404 and exc.code == "tile_missing":
                return None
            raise

    def set_retention_start(self, version: int, strict: bool = False) -> dict[str, Any]:
        return self._request(
            "POST", "/api/v1/admin/retention", {"version": version, "strict": strict}
        )

    def compact(self, checkpoint: Optional[int] = None, *, wait: bool = True) -> dict[str, Any]:
        body: dict[str, Any] = {"wait": wait}
        if checkpoint is not None:
            body["checkpoint"] = checkpoint
        doc = self._request("POST", "/api/v1/admin/compact", body)
        if wait:
            return doc.get("report", doc)
        return doc

    def compaction_status(self, job_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/admin/jobs/{job_id}")

    def wait_job(self, job_id: str, timeout: float = 120.0,
                 poll: float = 0.02) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            doc = self.compaction_status(job_id)
            if doc.get("status") in ("done", "error"):
                if doc.get("status") == "error":
                    raise WorkspaceError(doc.get("error", "compaction failed"))
                return doc.get("report", {})
            if time.monotonic() > deadline:
                raise TimeoutError(f"compaction job {job_id} did not finish in {timeout}s")
            time.sleep(poll)

    def disk_usage(self) -> dict[str, int]:
        return self._request("GET", "/api/v1/disk")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pmtiles.workspace",
        description="Reopenable local tile editing workspace over a PMTiles v3 base.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="manage a workspace and serve its HTTP API")
    serve.add_argument("--base", required=True, help="path to the fixed base PMTiles v3 archive")
    serve.add_argument("--root", required=True, help="workspace directory (created if needed)")
    serve.add_argument("--host", default="127.0.0.1", help="bind host (default 127.0.0.1)")
    serve.add_argument("--port", type=int, default=8765, help="bind port (default 8765; 0 = ephemeral)")
    serve.add_argument("--ready-file", help="write JSON {pid,port,url} when listening")

    init = sub.add_parser("init", help="create/verify a workspace and print its info")
    init.add_argument("--base", required=True)
    init.add_argument("--root", required=True)

    info = sub.add_parser("info", help="print workspace info as JSON")
    info.add_argument("--root", required=True)
    info.add_argument("--base", help="base path (required when the identity file must be verified)")

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command in ("init", "serve"):
        ws = TileWorkspace.open(args.base, args.root)
        if args.command == "init":
            print(json.dumps(ws.info(), indent=2, sort_keys=True))
            ws.close()
            return 0

        httpd = WorkspaceHTTPServer((args.host, args.port), ws)
        host, port = httpd.server_address[0], httpd.server_address[1]
        url = f"http://{host if host not in ('0.0.0.0', '') else '127.0.0.1'}:{port}"
        if args.ready_file:
            _atomic_write_json(args.ready_file, {"pid": os.getpid(), "host": host,
                                                 "port": port, "url": url})
        print(f"TILE_WORKSPACE_READY {json.dumps({'pid': os.getpid(), 'url': url, 'port': port, 'root': ws.root})}",
              flush=True)
        print(f"pmtiles tile workspace listening on {url} (root={ws.root})", flush=True)

        import signal

        stopping = threading.Event()

        def _stop(signum, frame):  # noqa: ARG001
            stopping.set()
            threading.Thread(target=httpd.shutdown, daemon=True).start()

        try:
            signal.signal(signal.SIGTERM, _stop)
            signal.signal(signal.SIGINT, _stop)
        except (ValueError, OSError):
            pass

        try:
            httpd.serve_forever(poll_interval=0.2)
        finally:
            httpd.server_close()
            ws.close()
        return 0

    if args.command == "info":
        if args.base:
            ws = TileWorkspace.open(args.base, args.root)
            try:
                print(json.dumps(ws.info(), indent=2, sort_keys=True))
            finally:
                ws.close()
            return 0
        identity_path = os.path.join(args.root, TileWorkspace.WORKSPACE_FILE)
        if not os.path.exists(identity_path):
            print(f"error: no workspace at {args.root}", file=sys.stderr)
            return 2
        print(json.dumps(_read_json(identity_path), indent=2, sort_keys=True))
        return 0

    parser.error(f"unknown command {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
