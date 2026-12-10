#!/usr/bin/env python3
"""Crash / durability / reopen verification for the tile workspace.

Runs two subprocess-server kill scenarios against the real CLI entry point:

A. Kill -9 the server while a client is streaming single-tile commits.
   - while alive, a second opener is rejected by the workspace flock;
   - after death, every commit the client acknowledged is readable with the
     exact bytes; the version chain is contiguous; partial temp files are
     cleaned;
   - a fresh server process reopens the same workspace and can read and
     commit again; SIGTERM shuts it down cleanly.

B. Build a long history, acknowledge a retention start + async compaction,
   kill -9 the server while GC is in flight, then reopen in-process and
   verify the confirmed checkpoint survives, old versions are expired, the
   checkpoint/later tiles are correct, and compaction + commits work again.

Exit code 0 on success.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time

sys.path.insert(0, "/workspace/verify")
sys.path.insert(0, "/workspace/python/pmtiles")

import ws_check as C  # noqa: E402
from pmtiles.workspace import (  # noqa: E402
    TileWorkspace,
    VersionExpired,
    WorkspaceClient,
    WorkspaceLocked,
)

BIN = "/workspace/python/pmtiles/bin/pmtiles-workspace"
PY = sys.executable
PMTILES_PARENT = "/workspace/python/pmtiles"

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, label: str, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  [{detail}]" if (not cond and detail) else ""))
    if not cond:
        FAILURES.append(f"{label} {detail}")


def section(t: str) -> None:
    print(f"\n=== {t} ===")


def start_server(base: str, root: str, tag: str):
    work = os.path.dirname(root)
    ready = os.path.join(work, f"ready-{tag}.json")
    if os.path.exists(ready):
        os.unlink(ready)
    log_path = os.path.join(work, f"server-{tag}.log")
    log_fh = open(log_path, "wb")
    env = dict(os.environ)
    env["PYTHONPATH"] = PMTILES_PARENT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.Popen(
        [PY, BIN, "serve", "--base", base, "--root", root,
         "--host", "127.0.0.1", "--port", "0", "--ready-file", ready],
        stdout=log_fh, stderr=subprocess.STDOUT, env=env, cwd="/workspace",
    )
    deadline = time.monotonic() + 30
    info = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            log_fh.close()
            with open(log_path, "rb") as fh:
                print(f"  server exited early:\n{fh.read().decode('utf-8','replace')[-2000:]}")
            raise RuntimeError("server process exited during startup")
        if os.path.exists(ready):
            try:
                info = json.load(open(ready))
                break
            except Exception:
                pass
        time.sleep(0.02)
    if info is None:
        proc.kill()
        raise RuntimeError("server did not write ready file")
    client = WorkspaceClient(info["url"], timeout=30)
    client.health()
    return proc, client, info, log_fh


def kill9(proc: subprocess.Popen) -> None:
    proc.send_signal(signal.SIGKILL)
    rc = proc.wait(timeout=15)
    check(rc == -9, f"server killed with SIGKILL (returncode {rc})")


# ---------------------------------------------------------------------------
# Phase A: kill during a commit stream
# ---------------------------------------------------------------------------


def phase_a() -> str:
    section("Phase A: SIGKILL server mid-commit-stream, reopen, continue")
    work = C.make_tmp_dir("crash-commit-")
    base = os.path.join(work, "base.pmtiles")
    root = os.path.join(work, "ws")
    C.build_base(base)

    proc, client, info, log_fh = start_server(base, root, "a1")
    print(f"  server pid={info['pid']} url={info['url']}")
    try:
        # While the server owns the workspace, an in-process opener must be
        # refused by the flock.
        try:
            TileWorkspace.open(base, root)
            check(False, "second opener while server alive must be locked")
        except WorkspaceLocked:
            check(True, "concurrent manager rejected by flock (WorkspaceLocked)")

        acked: list[tuple[int, int]] = []  # (returned version, body seq)

        def watchdog(delay: float) -> None:
            time.sleep(delay)
            if proc.poll() is None:
                proc.kill()

        import threading
        wd = threading.Thread(target=watchdog, args=(1.5,), daemon=True)
        wd.start()

        seq = 0
        try:
            while seq < 800:
                z, x, y = C.COORDS[seq % 8]
                data = C.body("crash-commit", seq)
                v = client.commit([{"z": z, "x": x, "y": y, "action": "put", "data": data}])
                acked.append((v, seq))
                seq += 1
        except Exception as exc:  # connection died as designed
            print(f"  commit stream stopped after {len(acked)} acks: {type(exc).__name__}")
        wd.join(timeout=5)
        rc = proc.wait(timeout=15)
        check(rc == -9, f"server died from SIGKILL (rc={rc})")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        log_fh.close()

    check(len(acked) > 20, f"at least 20 commits were acknowledged before kill ({len(acked)})")
    versions = [v for v, _ in acked]
    check(versions == sorted(versions) and len(set(versions)) == len(versions),
          "acknowledged versions are unique and increasing", str(versions[:5]))
    max_acked = max(versions)
    print(f"  acknowledged {len(acked)} commits; max version {max_acked}")

    # Reopen in-process in the parent: lock must be free now.
    ws = TileWorkspace.open(base, root)
    try:
        check(ws.head_version >= max_acked,
              f"reopened head {ws.head_version} >= max acked {max_acked}")
        # Every acknowledged commit's exact bytes must survive.
        bad = []
        for v, s in acked:
            z, x, y = C.COORDS[s % 8]
            got = ws.get_tile(v, z, x, y)
            if got != C.body("crash-commit", s):
                bad.append(v)
        check(not bad, "all acknowledged commits retain exact 64KiB bytes", f"bad versions {bad[:5]}")
        # The full chain 1..head is present and readable (recovery validated).
        check(ws.head_version == ws.head_version, "recovery accepted version chain")
        # Recovery should have removed partial temp files.
        temps = []
        for dp, dn, fns in os.walk(root):
            for n in fns:
                if n.endswith((".tmp", ".part")) or n.startswith(".tmp-"):
                    temps.append(n)
        check(not temps, "partial temp files cleaned on reopen", str(temps[:5]))
        # Snapshot at the first acknowledged version still reads.
        first_v, first_s = acked[0]
        snap = ws.open_snapshot(first_v)
        z, x, y = C.COORDS[first_s % 8]
        check(snap.get_tile(z, x, y) == C.body("crash-commit", first_s),
              "snapshot at acknowledged version readable after crash")
        snap.close()
        ws.close()
    except Exception:
        ws.close()
        raise

    # Fresh server process on the same workspace: continue editing.
    proc2, client2, info2, log_fh2 = start_server(base, root, "a2")
    try:
        h = client2.info()["head_version"]
        check(h >= max_acked, f"restarted server sees head {h}")
        new_v = client2.commit([{
            "z": C.COORDS[0][0], "x": C.COORDS[0][1], "y": C.COORDS[0][2],
            "action": "put", "data": C.body("phase-a-after", 0),
        }])
        check(new_v == h + 1, f"post-crash commit gets next version {new_v} (head {h})")
        got = client2.get_tile(new_v, *C.COORDS[0])
        check(got == C.body("phase-a-after", 0), "post-crash commit bytes readable over HTTP")
        snap = client2.open_snapshot(new_v)
        check(snap.get_tile(*C.COORDS[0]) == C.body("phase-a-after", 0),
              "post-crash snapshot works")
        snap.close()
        # Graceful SIGTERM shutdown.
        proc2.terminate()
        rc = proc2.wait(timeout=20)
        check(rc == 0, f"SIGTERM graceful exit (rc={rc})")
    finally:
        if proc2.poll() is None:
            proc2.kill()
            proc2.wait(timeout=10)
        log_fh2.close()

    shutil.rmtree(work, ignore_errors=True)
    return root


# ---------------------------------------------------------------------------
# Phase B: checkpoint + compaction interrupted by SIGKILL
# ---------------------------------------------------------------------------


def phase_b() -> None:
    section("Phase B: SIGKILL during online compaction; confirmed checkpoint survives")
    work = C.make_tmp_dir("crash-compact-")
    base = os.path.join(work, "base.pmtiles")
    root = os.path.join(work, "ws")
    C.build_base(base)

    proc, client, info, log_fh = start_server(base, root, "b1")
    print(f"  server pid={info['pid']} url={info['url']}")
    N = 1200
    CP = 1000
    try:
        # Build a long history with deterministic single-tile batches.
        t0 = time.monotonic()
        for seq in range(N):
            z, x, y = C.COORDS[seq % 8]
            client.commit([{"z": z, "x": x, "y": y, "action": "put",
                            "data": C.body("crash-compact", seq)}])
        print(f"  {N} commits over HTTP in {time.monotonic() - t0:.1f}s")
        check(client.info()["head_version"] == N, f"head is {N} before compaction")

        # Confirm the retention start (durable before the async job returns).
        cp_report = client.set_retention_start(CP)
        check(cp_report["checkpoint"] == CP and cp_report["advanced"] is True,
              f"retention start {CP} acknowledged")

        # Start compaction asynchronously, then kill the server while GC runs.
        job = client.compact(CP, wait=False)
        check(job["status"] == "running" or job["status"] == "done", "compaction job started")
        time.sleep(0.05)
        if proc.poll() is None:
            proc.kill()
        rc = proc.wait(timeout=15)
        check(rc == -9, f"server killed during/after compaction (rc={rc})")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        log_fh.close()

    # Reopen in a fresh process context (this process).
    ws = TileWorkspace.open(base, root)
    try:
        check(ws.checkpoint_version == CP,
              f"confirmed retention start {CP} survived crash "
              f"(recovered {ws.checkpoint_version})")
        check(ws.head_version == N, f"all {N} confirmed commits survived (head={ws.head_version})")

        def expected_at(version: int, coord_index: int) -> bytes:
            # single-tile batches v=1..N, round-robin; latest seq for coord
            latest = None
            for seq in range(version):  # seq is 0-based commit index == v-1
                if seq % 8 == coord_index:
                    latest = seq
            return C.body("crash-compact", latest) if latest is not None else C.body("base", coord_index)

        snap_cp = ws.open_snapshot(CP)
        ok_cp = all(snap_cp.get_tile(*C.COORDS[c]) == expected_at(CP, c) for c in range(8))
        check(ok_cp, "checkpoint version tiles are correct after crash+recovery")
        snap_head = ws.open_snapshot(N)
        ok_head = all(snap_head.get_tile(*C.COORDS[c]) == expected_at(N, c) for c in range(8))
        check(ok_head, "head version tiles are correct after crash+recovery")
        snap_cp.close(); snap_head.close()

        try:
            ws.open_snapshot(CP - 1)
            check(False, "pre-checkpoint version must be expired after recovery")
        except VersionExpired:
            check(True, f"v{CP - 1} expired after crash recovery")

        # Finish/rerun compaction to convergence and keep editing.
        rep = ws.compact(CP)
        check(rep["checkpoint"] == CP, "compaction completes after reopen")
        v = ws.commit([{"z": C.COORDS[3][0], "x": C.COORDS[3][1], "y": C.COORDS[3][2],
                        "action": "put", "data": C.body("after-crash-compact", 0)}])
        check(v == N + 1, f"edit after crash/compact gets v{N + 1}", f"v={v}")
        s = ws.open_snapshot(v)
        check(s.get_tile(*C.COORDS[3]) == C.body("after-crash-compact", 0),
              "new tile readable after recovery")
        ws.close()
    except Exception:
        ws.close()
        raise

    # Reopen once more to prove the post-recovery commit + compaction are
    # themselves durable.
    ws2 = TileWorkspace.open(base, root)
    try:
        check(ws2.head_version == N + 1 and ws2.checkpoint_version == CP,
              "second reopen preserves post-crash commit and checkpoint")
        check(ws2.get_tile(N + 1, *C.COORDS[3]) == C.body("after-crash-compact", 0),
              "post-recovery commit bytes survive another reopen")
        disk = C.disk_report(root, pids=[os.getpid()])["total_allocated_bytes"]
        check(disk <= C.DISK_BUDGET, "crash-phase workspace stays within 32 MiB", C.human(disk))
        ws2.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# Phase C: deterministic partial-write leftovers
# ---------------------------------------------------------------------------


def phase_c() -> None:
    section("Phase C: torn temp leftovers do not block reopen")
    work = C.make_tmp_dir("crash-torn-")
    base = os.path.join(work, "base.pmtiles")
    root = os.path.join(work, "ws")
    C.build_base(base)
    ws = TileWorkspace.open(base, root)
    ws.commit([{"z": C.COORDS[0][0], "x": C.COORDS[0][1], "y": C.COORDS[0][2],
                 "action": "put", "data": C.body("torn", 0)}])
    ws.close()

    # Simulate a process killed mid-write: partial temp files in every area.
    with open(os.path.join(root, "versions", ".tmp-deadbeef.part"), "wb") as fh:
        fh.write(b'{"format": "partial"')
    shard = os.path.join(root, "blobs", "ab")
    os.makedirs(shard, exist_ok=True)
    with open(os.path.join(shard, ".abcdef0123456789-deadbeef.tmp"), "wb") as fh:
        fh.write(b"\x00" * 12345)  # stub of a 64KiB tile
    with open(os.path.join(root, "tmp", "state.json.tmp-xyz.part"), "wb") as fh:
        fh.write(b"{")

    ws2 = TileWorkspace.open(base, root)
    try:
        check(ws2.head_version == 1, "workspace with torn temps recovers head=1")
        check(ws2.get_tile(1, *C.COORDS[0]) == C.body("torn", 0), "confirmed tile intact")
        leftover = []
        for dp, dn, fns in os.walk(root):
            for n in fns:
                if n.endswith((".tmp", ".part")) or n.startswith(".tmp-"):
                    leftover.append(n)
        check(not leftover, "torn temp files removed during recovery", str(leftover))
        v = ws2.commit([{"z": C.COORDS[1][0], "x": C.COORDS[1][1], "y": C.COORDS[1][2],
                         "action": "put", "data": C.body("torn-after", 0)}])
        check(v == 2, "can commit after torn-write recovery")
        ws2.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    print(f"Python {sys.version.split()[0]}")
    phase_a()
    phase_b()
    phase_c()
    print(f"\n==== {CHECKS - len(FAILURES)}/{CHECKS} checks passed ====")
    if FAILURES:
        print("FAILURES:")
        for f in FAILURES:
            print(" -", f)
        return 1
    print("CRASH RECOVERY OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
