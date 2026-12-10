#!/usr/bin/env python3
"""Convenience launcher for the PMTiles tile editing workspace HTTP service.

Equivalent to::

    python3 -m pmtiles.workspace serve --base BASE.pmtiles --root WORKDIR [options]

Example::

    python3 /workspace/serve_workspace.py \\
        --base /path/to/base.pmtiles --root /path/to/workspace \\
        --host 127.0.0.1 --port 8765 --ready-file /tmp/ws-ready.json
"""

import os
import sys

sys.path.insert(0, "/workspace/python/pmtiles")

from pmtiles.workspace import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
