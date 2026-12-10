"""Tests for the command-line entry point (``python -m pmtiles_sample``)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile

from builders import build_archive, feature, gzip_bytes, layer, tile, value_string


def _tile() -> bytes:
    keys = ["access"]
    values = [value_string("private"), value_string("public")]
    f1 = feature(1, [0, 0], 1, [(1, 1, [(1, 1)])])
    f2 = feature(2, [0, 1], 1, [(1, 1, [(2, 2)])])
    return tile(layer("roads", [f1, f2], keys, values))


def _archive() -> str:
    fd, path = tempfile.mkstemp(suffix=".pmtiles")
    with os.fdopen(fd, "wb") as fh:
        fh.write(build_archive({(5, 10, 12): gzip_bytes(_tile())}))
    return path


def _run(args):
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ)
    # Exercise the real module entry point; cwd is on sys.path so the
    # in-tree package resolves without installation.
    cmd = [sys.executable, "-m", "pmtiles_sample", *args]
    return subprocess.run(
        cmd, cwd=repo_root, capture_output=True, env=env, check=False
    )


def test_cli_writes_filtered_sample_to_file():
    archive = _archive()
    fd, out_path = tempfile.mkstemp(suffix=".mvt")
    os.close(fd)
    try:
        result = _run([
            archive, "5", "10", "12",
            "--layer", "roads", "--attr", "access", "--value", "private",
            "--allow", "access", "-o", out_path,
        ])
        assert result.returncode == 0, result.stderr.decode()
        with open(out_path, "rb") as fh:
            data = fh.read()
        assert data and b"roads" in data
        assert b"public" not in data
    finally:
        os.unlink(archive)
        os.unlink(out_path)


def test_cli_empty_match_writes_zero_bytes():
    archive = _archive()
    fd, out_path = tempfile.mkstemp(suffix=".mvt")
    os.close(fd)
    try:
        result = _run([
            archive, "5", "10", "12",
            "--layer", "roads", "--attr", "access", "--value", "nope",
            "--allow", "access", "-o", out_path,
        ])
        assert result.returncode == 0, result.stderr.decode()
        assert os.path.getsize(out_path) == 0
    finally:
        os.unlink(archive)
        os.unlink(out_path)


def test_cli_missing_coordinate_exit_code():
    archive = _archive()
    try:
        result = _run([
            archive, "5", "11", "12",
            "--layer", "roads", "--attr", "access", "--value", "private",
            "--allow", "access",
        ])
        assert result.returncode == 2
        assert b"not present" in result.stderr
    finally:
        os.unlink(archive)


def test_cli_invalid_tile_exit_code():
    # Truncate the gzip body inside the archive and expect the invalid code.
    archive = _archive()
    try:
        with open(archive, "r+b") as fh:
            fh.seek(-5, os.SEEK_END)
            fh.write(b"\x00" * 5)
        result = _run([
            archive, "5", "10", "12",
            "--layer", "roads", "--attr", "access", "--value", "private",
            "--allow", "access",
        ])
        assert result.returncode == 3
        assert b"z=5 x=10 y=12" in result.stderr
    finally:
        os.unlink(archive)
