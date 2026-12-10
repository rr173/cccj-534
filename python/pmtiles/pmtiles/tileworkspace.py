"""Alternative import path for the tile editing workspace.

The canonical implementation lives in :mod:`pmtiles.workspace`; this module
re-exports it under the ``pmtiles.tileworkspace`` name for callers that prefer
that vocabulary.
"""

from .workspace import (  # noqa: F401
    FORMAT_WORKSPACE,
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

# Even more explicit aliases
TileWorkspaceManager = TileWorkspace
TileWorkspaceSnapshot = Snapshot
WorkspaceSnapshot = Snapshot
ExpiredVersionError = VersionExpired
VersionExpiredError = VersionExpired

__all__ = [
    "TileWorkspace",
    "Workspace",
    "TileEditWorkspace",
    "LocalTileWorkspace",
    "TileWorkspaceManager",
    "Snapshot",
    "TileWorkspaceSnapshot",
    "WorkspaceSnapshot",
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
    "ExpiredVersionError",
    "VersionExpiredError",
    "RetentionRegression",
    "SnapshotClosed",
    "WorkspaceClosed",
    "WorkspaceHTTPError",
    "main",
    "measure_workspace_disk",
    "normalize_changes",
    "open_workspace",
]
