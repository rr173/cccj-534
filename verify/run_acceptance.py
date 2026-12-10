#!/usr/bin/env python3
"""Acceptance harness for the reopenable PMTiles tile workspace.

Reproduces the scenario from the task statement verbatim in spirit:

* eight fixed XYZ coordinates;
* 2,048 overwrite commits, each a distinct 64 KiB incompressible tile;
* one snapshot opened before the overwrites (version 0) and one at the 32nd
  overwrite (version 32), both still open at compaction completion;
* retention start at version 2032 (before the last 16 overwrites);
* one extra 64 KiB single-tile batch confirmed while compaction runs;
* after compaction: every required version readable, old versions expired for
  NEW snapshots, the two old snapshots still serve their pinned versions;
* actual allocated workspace disk <= 32 MiB including temp files and
  deleted/open files (base archive excluded);
* base file untouched.

Also exercises the threaded HTTP service and concurrent callers.

Exit code 0 means every assertion passed.
"""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, "/workspace/verify")
sys.path.insert(0, "/workspace/python/pmtiles")

import ws_check as C  # noqa: E402
from pmtiles.workspace import (  # noqa: E402
    TileWorkspace,
    VersionExpired,
    WorkspaceClient,
    WorkspaceHTTPServer,
    _sha256_file,
)

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, label: str, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}  {detail}")
        FAILURES.append(f"{label} {detail}")


def section(title: str) -> None:
    print(f"\n=== {title} ===")


# ---------------------------------------------------------------------------
# Scenario 1: the exact disk/history workload
# ---------------------------------------------------------------------------


def run_disk_scenario() -> None:
    section("Scenario 1: 2048 x 64KiB overwrites, snapshots, online compaction, 32MiB budget")
    work = C.make_tmp_dir("disk-scenario-")
    base_path = os.path.join(work, "field-base.pmtiles")
    root = os.path.join(work, "workspace")
    C.build_base(base_path)
    base_sha_before = _sha256_file(base_path)
    base_size = os.path.getsize(base_path)
    print(f"  base archive: {C.human(base_size)} sha256={base_sha_before[:16]}...")

    ws = TileWorkspace.open(base_path, root)
    try:
        coords = C.COORDS
        base_bodies = [C.body("base", i) for i in range(len(coords))]

        # Snapshot A: before any overwrite -> version 0 (the base).
        snap0 = ws.open_snapshot(0)
        check(snap0.version == 0, "snapshot A pinned at version 0")

        # 2048 distinct overwrite bodies, round-robin over the 8 coordinates.
        ov = [C.body("overwrite", i) for i in range(2048)]

        def change_for(index: int, data: bytes) -> dict:
            z, x, y = coords[index % 8]
            return {"z": z, "x": x, "y": y, "action": "replace", "data": data}

        t0 = time.monotonic()
        for i in range(32):
            v = ws.commit([change_for(i, ov[i])])
            assert v == i + 1, (v, i + 1)
        # Snapshot B: at the 32nd overwrite -> version 32.  Do NOT read it yet.
        snap32 = ws.open_snapshot(32)
        check(snap32.version == 32, "snapshot B pinned at version 32")

        for i in range(32, 2032):
            v = ws.commit([change_for(i, ov[i])])
            assert v == i + 1
        check(ws.head_version == 2032, "first 2032 overwrites committed",
              f"head={ws.head_version}")
        commit_elapsed = time.monotonic() - t0
        print(f"  2032 commits in {commit_elapsed:.2f}s")

        # Retention start at 2032 and online compaction (background job).
        job = ws.start_compaction(2032)
        check(job.checkpoint == 2032, "compaction job targets checkpoint 2032")

        # While compaction runs, keep reading BOTH old snapshots from other
        # threads (the prompt's "整理期间两个旧快照都能继续读").
        stop_readers = threading.Event()
        reader_errors: list[Exception] = []
        reader_reads = {"n": 0}
        rlock = threading.Lock()

        def old_snapshot_reader() -> None:
            try:
                while not stop_readers.is_set():
                    for c in range(8):
                        a = snap0.get_tile(*coords[c])
                        if a != base_bodies[c]:
                            raise AssertionError("snap0 changed during compaction")
                        b = snap32.get_tile(*coords[c])
                        if b != ov[c + 24]:
                            raise AssertionError("snap32 changed during compaction")
                    with rlock:
                        reader_reads["n"] += 1
            except Exception as exc:  # noqa: BLE001
                reader_errors.append(exc)

        readers = [threading.Thread(target=old_snapshot_reader, daemon=True) for _ in range(4)]
        for t in readers:
            t.start()

        # The last 16 overwrites (indices 2032..2047), issued after the
        # retention start / compaction began.
        last_versions = []
        for i in range(2032, 2048):
            last_versions.append(ws.commit([change_for(i, ov[i])]))
        check(last_versions == list(range(2033, 2049)), "last 16 overwrites got versions 2033..2048",
              f"got {last_versions[:3]}...")

        # The extra in-compaction batch: one 64KiB replacement.
        extra = C.body("extra-batch", 0)
        extra_v = ws.commit([{
            "z": coords[0][0], "x": coords[0][1], "y": coords[0][2],
            "action": "replace", "data": extra,
        }])
        check(extra_v == 2049, "extra compaction-time batch confirmed as version 2049",
              f"v={extra_v}")

        # At least one post-start batch was confirmed while the job existed;
        # here the commit calls above all returned before waiting on the job.
        report = job.wait(timeout=120)
        stop_readers.set()
        for t in readers:
            t.join(timeout=10)
        check(not reader_errors, "both old snapshots readable concurrently during compaction",
              str(reader_errors[:2]))
        check(reader_reads["n"] >= 1, f"concurrent old-snapshot reads performed ({reader_reads['n']} rounds)")
        check(job.status == "done", "compaction job finished cleanly", job.error or "")
        print(f"  compaction report: deleted_versions={report['deleted_versions']} "
              f"deleted_blobs={report['deleted_blobs']} reclaimed="
              f"{C.human(report['reclaimed_allocated_bytes'])} elapsed={report['elapsed_seconds']}s")
        check(report["checkpoint"] == 2032, "compaction report checkpoint 2032")
        check(report["deleted_versions"] >= 2031, "versions older than 2032 were removed",
              f"deleted_versions={report['deleted_versions']}")

        # --- snapshot A (v0) still serves the untouched base --------------
        ok_a = all(snap0.get_tile(*coords[c]) == base_bodies[c] for c in range(8))
        check(ok_a, "snapshot A (v0) still reads original base bytes for all 8 coords")

        # --- snapshot B (v32), read for the FIRST time after compaction ----
        expected_v32 = [ov[c + 24] for c in range(8)]
        got_b = [snap32.get_tile(*coords[c]) for c in range(8)]
        check(all(g == e for g, e in zip(got_b, expected_v32)),
              "snapshot B (v32) serves v32 bodies for all coords "
              "(including never-read coordinates) after compaction")
        check(all(len(g) == C.BLOCK for g in got_b), "snapshot B bodies are 64 KiB")

        # --- new snapshots at checkpoint and later versions ----------------
        snap_cp = ws.open_snapshot(2032)
        expected_cp = [ov[c + 2024] for c in range(8)]
        check(all(snap_cp.get_tile(*coords[c]) == expected_cp[c] for c in range(8)),
              "new snapshot at retention start 2032 reads checkpoint state")

        snap_2048 = ws.open_snapshot(2048)
        expected_2048 = [ov[2040 + c] for c in range(8)]
        check(all(snap_2048.get_tile(*coords[c]) == expected_2048[c] for c in range(8)),
              "new snapshot at v2048 reads the last-16 state")

        snap_2049 = ws.open_snapshot(2049)
        check(snap_2049.get_tile(*coords[0]) == extra, "v2049 snapshot sees the extra tile")
        check(all(snap_2049.get_tile(*coords[c]) == expected_2048[c] for c in range(1, 8)),
              "v2049 snapshot leaves other 7 coords at v2048 state")

        # direct version reads agree
        check(ws.get_tile(2049, *coords[0]) == extra, "direct read at v2049")
        check(ws.get_tile(2032, *coords[3]) == ov[2024 + 3], "direct read at checkpoint")

        # --- versions before the start are expired for NEW snapshots -------
        for old_v in (0, 1, 32, 2031):
            try:
                ws.open_snapshot(old_v)
                check(False, f"new snapshot at expired v{old_v} must raise")
            except VersionExpired:
                check(True, f"new snapshot at v{old_v} reports VersionExpired")
        # direct reads of expired versions also fail explicitly
        try:
            ws.get_tile(100, *coords[0])
            check(False, "direct read of expired v100 must raise")
        except VersionExpired:
            check(True, "direct read of expired v100 reports VersionExpired")

        # --- already-open snapshots survive closing/reopening semantics ----
        check(not snap0.closed and not snap32.closed, "both original snapshots still open")
        snap_cp.close(); snap_2048.close(); snap_2049.close()

        # --- retention start never moves backwards ------------------------
        reg = ws.set_retention_start(100)
        check(reg["advanced"] is False and ws.checkpoint_version == 2032,
              "retention start cannot move backwards (noop report)")
        try:
            ws.set_retention_start(100, strict=True)
            check(False, "strict backward retention must raise")
        except Exception as exc:
            check(type(exc).__name__ == "RetentionRegression", "strict backward retention raises RetentionRegression")

        # --- base file untouched ------------------------------------------
        check(_sha256_file(base_path) == base_sha_before and os.path.getsize(base_path) == base_size,
              "original PMTiles base file is unchanged")

        # --- disk budget ---------------------------------------------------
        # Read snapshot B's tiles via its kept fds now (already done above);
        # measure the grader-style metric: directory blocks + deleted-open.
        report_disk = C.disk_report(root, pids=[os.getpid()])
        total = report_disk["total_allocated_bytes"]
        print(f"  disk: directory={C.human(report_disk['directory_allocated_bytes'])} "
              f"deleted-open={C.human(report_disk['open_deleted_allocated_bytes'])} "
              f"total={C.human(total)} (budget {C.human(C.DISK_BUDGET)})")
        print(f"  files={report_disk['file_count']} "
              f"deleted_fds={report_disk['open_deleted_fd_count']} "
              f"live_fds={report_disk['open_live_fd_count']}")
        check(total <= C.DISK_BUDGET, "workspace allocated disk <= 32 MiB",
              f"actual={total} ({C.human(total)})")

        # no leftover temp files
        leftovers = []
        for dp, dn, fns in os.walk(root):
            for n in fns:
                if n.endswith(".tmp") or n.endswith(".part") or n.startswith(".tmp-"):
                    leftovers.append(os.path.join(dp, n))
        check(not leftovers, "no temporary files left behind", str(leftovers[:5]))

        # close the two long-lived snapshots only AFTER measurement
        snap0.close()
        snap32.close()
        ws.close()

        # --- reopen the workspace and repeat the key checks ----------------
        ws2 = TileWorkspace.open(base_path, root)
        check(ws2.head_version == 2049 and ws2.checkpoint_version == 2032,
              "reopened workspace preserves head=2049 and checkpoint=2032")
        s = ws2.open_snapshot(2049)
        check(s.get_tile(*coords[0]) == extra, "after reopen: v2049 extra tile readable")
        s2032 = ws2.open_snapshot(2032)
        check(s2032.get_tile(*coords[5]) == ov[2024 + 5], "after reopen: checkpoint tile readable")
        try:
            ws2.open_snapshot(2031)
            check(False, "after reopen: v2031 still expired")
        except VersionExpired:
            check(True, "after reopen: v2031 still expired")
        # can still edit and compact after reopen
        v_new = ws2.commit([{"z": coords[2][0], "x": coords[2][1], "y": coords[2][2],
                             "action": "replace", "data": C.body("after-reopen", 0)}])
        check(v_new == 2050, "after reopen: new commit gets v2050", f"v={v_new}")
        rep2 = ws2.compact(2032)
        check(rep2["checkpoint"] == 2032 and rep2["head"] == 2050,
              "after reopen: compaction runs again", str(rep2))
        s2 = ws2.open_snapshot(2050)
        check(s2.get_tile(*coords[2]) == C.body("after-reopen", 0), "after reopen: new tile readable")
        ws2.close()

        # final disk after reopen/compact still within budget
        final_disk = C.disk_report(root, pids=[os.getpid()])["total_allocated_bytes"]
        check(final_disk <= C.DISK_BUDGET, "final disk still <= 32 MiB after reopen+compact",
              C.human(final_disk))
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# Scenario 2: threaded HTTP service + concurrent callers
# ---------------------------------------------------------------------------


def run_http_scenario() -> None:
    section("Scenario 2: threaded HTTP server, client, concurrent callers")
    work = C.make_tmp_dir("http-scenario-")
    base_path = os.path.join(work, "base.pmtiles")
    root = os.path.join(work, "ws")
    C.build_base(base_path, coords=[(8, 10, 10), (8, 11, 11)])
    ws = TileWorkspace.open(base_path, root)
    server = WorkspaceHTTPServer(("127.0.0.1", 0), ws)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    client = WorkspaceClient(f"http://127.0.0.1:{port}", timeout=30)
    try:
        health = client.health()
        check(health["ok"] is True, "HTTP /healthz ok")
        info = client.info()
        check(info["head_version"] == 0 and info["base"]["tile_type"] == "MVT",
              "HTTP info reports head 0 and base tile type MVT")

        tile_a = C.body("http-a", 0)
        v1 = client.commit([{"z": 8, "x": 10, "y": 10, "action": "replace", "data": tile_a}])
        check(v1 == 1, "HTTP commit returns version 1")
        got = client.get_tile(1, 8, 10, 10)
        check(got == tile_a, "HTTP raw tile read matches committed bytes")
        base_tile = client.get_tile(1, 8, 11, 11)
        check(base_tile == C.body("base", 1), "HTTP unmodified coordinate served from base")

        snap = client.open_snapshot(1)
        check(snap.version == 1 and snap.id.startswith("snap-"), "HTTP snapshot opened")
        check(snap.get_tile(8, 10, 10) == tile_a, "HTTP snapshot tile read")
        check(snap.get_tile(8, 11, 11) == C.body("base", 1), "HTTP snapshot base tile read")

        v2 = client.commit([{"z": 8, "x": 11, "y": 11, "action": "remove"}])
        check(v2 == 2, "HTTP remove commit v2")
        check(client.get_tile(2, 8, 11, 11) is None, "HTTP removed tile -> missing (None)")
        check(snap.get_tile(8, 11, 11) == C.body("base", 1), "old HTTP snapshot unaffected by removal")
        snap.close()

        # retention + async compact over HTTP
        cp = client.set_retention_start(1)
        check(cp["checkpoint"] == 1, "HTTP retention set at 1")
        job = client.compact(1, wait=False)
        report = client.wait_job(job["job_id"], timeout=60)
        check(report["checkpoint"] == 1, "HTTP async compaction job completes")
        try:
            client.open_snapshot(0)
            check(False, "HTTP expired v0 snapshot must error")
        except Exception as exc:
            check(getattr(exc, "http_status", None) == 410 and exc.code == "version_expired",
                  "HTTP expired version returns 410 version_expired", str(exc))
        s1 = client.open_snapshot(1)
        check(s1.get_tile(8, 10, 10) == tile_a, "HTTP checkpoint snapshot still readable")
        s1.close()

        # concurrent callers: 16 threads x 50 single-tile commits on disjoint
        # z10 coordinates -> versions must be exactly 1..800 after the above
        # (this workspace already has v1,v2; use a fresh workspace instead)
    finally:
        server.shutdown()
        server.server_close()
        ws.close()
        shutil.rmtree(work, ignore_errors=True)

    # fresh workspace purely for the contention test
    work = C.make_tmp_dir("http-concurrent-")
    base_path = os.path.join(work, "base.pmtiles")
    root = os.path.join(work, "ws")
    C.build_base(base_path, coords=[(10, 0, 0)])
    ws = TileWorkspace.open(base_path, root)
    server = WorkspaceHTTPServer(("127.0.0.1", 0), ws)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    client = WorkspaceClient(f"http://127.0.0.1:{port}", timeout=60)
    try:
        N_THREADS, PER = 16, 50
        results: list[int] = []
        errors: list[Exception] = []
        lock = threading.Lock()

        def worker(tid: int) -> None:
            try:
                local = []
                for k in range(PER):
                    z, x, y = 10, tid, k  # unique coordinate per (thread, k)
                    data = C.body(f"concurrent-{tid}-{k}", 0, block=4096)
                    v = client.commit([{"z": z, "x": x, "y": y, "action": "put", "data": data}])
                    local.append((v, data))
                with lock:
                    results.extend(v for v, _ in local)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        with ThreadPoolExecutor(max_workers=N_THREADS) as pool:
            futs = [pool.submit(worker, t) for t in range(N_THREADS)]
            for f in futs:
                f.result()
        check(not errors, "concurrent HTTP commits without errors", str(errors[:2]))
        check(sorted(results) == list(range(1, N_THREADS * PER + 1)),
              "concurrent commits receive contiguous unique versions 1..800",
              f"count={len(results)} min={min(results) if results else None} max={max(results) if results else None}")

        # concurrent snapshot readers while more commits happen
        snapshots = [client.open_snapshot(0) for _ in range(8)]
        read_ok = []

        def reader(snap) -> None:
            for _ in range(20):
                read_ok.append(snap.get_tile(10, 0, 0) == C.body("base", 0))

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(reader, snapshots))
        check(all(read_ok) and len(read_ok) == 160, "8 concurrent v0 snapshot readers see base tile")
        for s in snapshots:
            s.close()

        # compaction concurrently with commits (stress the online guarantee)
        cp_job = client.compact(1, wait=False)  # checkpoint v1; v1 exists
        extra_versions = []

        def committer() -> None:
            for k in range(100):
                extra_versions.append(client.commit([{
                    "z": 10, "x": 100 + (k % 8), "y": 200 + k,
                    "action": "put", "data": C.body(f"race-{k}", 0, block=4096),
                }]))

        t = threading.Thread(target=committer)
        t.start()
        report = client.wait_job(cp_job["job_id"], timeout=120)
        t.join(timeout=60)
        check(not t.is_alive(), "committer during compaction finishes")
        check(len(extra_versions) == 100 and all(v > 1 for v in extra_versions),
              "100 batches committed during/after compaction all acknowledged",
              f"first={extra_versions[:3]} last={extra_versions[-3:] if extra_versions else None}")
        check(report["checkpoint"] == 1, "concurrent compaction report ok")
    finally:
        server.shutdown()
        server.server_close()
        ws.close()
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# Scenario 3: in-process multi-thread contention + batch atomicity
# ---------------------------------------------------------------------------


def run_thread_scenario() -> None:
    section("Scenario 3: in-process thread contention and batch atomicity")
    work = C.make_tmp_dir("thread-scenario-")
    base_path = os.path.join(work, "base.pmtiles")
    root = os.path.join(work, "ws")
    C.build_base(base_path, coords=[(9, 0, 0)])
    ws = TileWorkspace.open(base_path, root)
    try:
        versions: list[int] = []
        errors: list[Exception] = []
        vlock = threading.Lock()

        def worker(tid: int) -> None:
            try:
                for k in range(100):
                    batch = [
                        {"z": 9, "x": tid, "y": k, "action": "put",
                         "data": C.body(f"t{tid}-{k}", 1, block=8192)},
                        {"z": 9, "x": tid + 50, "y": k, "action": "put",
                         "data": C.body(f"t{tid}-{k}-2", 2, block=8192)},
                    ]
                    v = ws.commit(batch)
                    with vlock:
                        versions.append(v)
            except Exception as exc:  # noqa: BLE001
                with vlock:
                    errors.append(exc)

        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(worker, range(12)))
        check(not errors, "12 threads x 100 two-tile batches commit", str(errors[:2]))
        check(sorted(versions) == list(range(1, 1201)), "1200 batches -> contiguous versions 1..1200")
        check(ws.head_version == 1200, "head is 1200")

        # a failing batch (duplicate coordinate) changes nothing
        before = ws.head_version
        try:
            ws.commit([
                {"z": 9, "x": 0, "y": 0, "data": b"x"},
                {"z": 9, "x": 0, "y": 0, "data": b"y"},
            ])
            check(False, "duplicate-in-batch must fail")
        except Exception as exc:
            check(exc.code == "invalid_batch", "duplicate-in-batch rejected as invalid_batch")
        check(ws.head_version == before, "failed batch does not advance version")

        # bad digest rejected before any write
        try:
            ws.commit([{"z": 9, "x": 1, "y": 1, "data": b"abc",
                        "sha256": "0" * 64}])
            check(False, "bad sha256 must fail")
        except Exception as exc:
            check(exc.code == "invalid_batch", "sha256 mismatch rejected")
        check(ws.head_version == before, "digest failure does not advance version")
    finally:
        ws.close()
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    print(f"Python {sys.version.split()[0]}; budget {C.human(C.DISK_BUDGET)}")
    run_disk_scenario()
    run_http_scenario()
    run_thread_scenario()
    print(f"\n==== {CHECKS - len(FAILURES)}/{CHECKS} checks passed ====")
    if FAILURES:
        print("FAILURES:")
        for f in FAILURES:
            print(" -", f)
        return 1
    print("ACCEPTANCE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
