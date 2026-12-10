"""Top-level ``tileworkspace`` package shim.

The implementation is maintained inside the PMTiles Python package at
``/workspace/python/pmtiles/pmtiles/workspace.py`` (alongside
``pmtiles.patch``).  Importing this package makes the same API available as
``import tileworkspace`` when ``/workspace`` is on ``sys.path``.
"""

from __future__ import annotations

import os
import sys

_PMTILES_PKG_PARENT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "python",
    "pmtiles",
)
if os.path.isdir(_PMTILES_PKG_PARENT) and _PMTILES_PKG_PARENT not in sys.path:
    sys.path.insert(0, _PMTILES_PKG_PARENT)

from pmtiles.workspace import (  # noqa: E402,F401
    CompactionJob,
    InvalidBatch,
    InvalidCoordinate,
    RemoteSnapshot,
    RetentionRegression,
    Snapshot,
    SnapshotClosed,
    TileChange,
    TileWorkspace,
    Workspace,
    WorkspaceClosed,
    WorkspaceClient,
    WorkspaceError,
    WorkspaceHTTPServer,
    WorkspaceHTTPError,
    WorkspaceLocked,
    WorkspaceOpenError,
    VersionError,
    VersionExpired,
    VersionNotFound,
    LocalTileWorkspace,
    TileEditWorkspace,
    main,
    measure_workspace_disk,
    normalize_changes,
    open_workspace,
)

__all__ = [
    "TileWorkspace",
    "Workspace",
    "TileEditWorkspace",
    "LocalTileWorkspace",
    "Snapshot",
    "RemoteSnapshot",
    "TileChange",
    "CompactionJob",
    "WorkspaceClient",
    "WorkspaceHTTPServer",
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
    "open_workspace",
    "measure_workspace_disk",
    "normalize_changes",
    "main",
]

__version__ = "1.0.0"
