"""Top-level ``pmtiles_workspace`` shim.

Allows ``from pmtiles_workspace import TileWorkspace`` when ``/workspace`` is
on ``sys.path``.  The implementation lives in
``/workspace/python/pmtiles/pmtiles/workspace.py``.
"""

from __future__ import annotations

import os
import sys

_PKG_PARENT = "/workspace/python/pmtiles"
if os.path.isdir(_PKG_PARENT) and _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from pmtiles.workspace import *  # noqa: E402,F401,F403
from pmtiles.workspace import (  # noqa: E402,F401
    TileWorkspace,
    Workspace,
    Snapshot,
    CompactionJob,
    WorkspaceClient,
    WorkspaceHTTPServer,
    VersionExpired,
    VersionNotFound,
    InvalidBatch,
    RetentionRegression,
    WorkspaceLocked,
    open_workspace,
    measure_workspace_disk,
    main,
)

__all__ = [
    "TileWorkspace", "Workspace", "Snapshot", "CompactionJob", "WorkspaceClient",
    "WorkspaceHTTPServer", "VersionExpired", "VersionNotFound", "InvalidBatch",
    "RetentionRegression", "WorkspaceLocked", "open_workspace",
    "measure_workspace_disk", "main",
]
