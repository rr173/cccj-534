#!/usr/bin/env python3
"""The exact 2048 x 64KiB / 32 MiB scenario driven through the CLI HTTP
server in a separate process, with the two long-lived snapshots held
server-side and disk accounting including the server's open file descriptors.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, "/workspace/verify")
sys.path.insert(0, "/workspace/python/pmtiles")

import ws_check as C  # noqa: E402
from pmtiles.workspace import measure_workspace_disk  # noqa: E402
from run_crash import start_server  # noqa: E402


def main() -> int:
    work = tempfile.mkdtemp(prefix="http-disk-")
    base = os.path.join(work, "base.pmtiles")
    root = os.path.join(work, "ws")
    C.build_base(base)
    coords = C.COORDS
    base_bodies = [C.body("base", i) for i in range(8)]
    ov = [C.body("overwrite", i) for i in range(2048)]
    extra = C.body("extra-batch", 0)

    proc, client, info, log_fh = start_server(base, root, "disk")
    server_pid = info["pid"]
    failures: list[str] = []

    def check(cond: bool, label: str, detail: str = "") -> None:
        print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  [{detail}]" if detail and not cond else ""))
        if not cond:
            failures.append(label)

    try:
        t0 = time.monotonic()
        snap0 = client.open_snapshot(0)
        for i in range(32):
            z, x, y = coords[i % 8]
            v = client.commit([{"z": z, "x": x, "y": y, "action": "replace", "data": ov[i]}])
            assert v == i + 1
        snap32 = client.open_snapshot(32)

        for i in range(32, 2032):
            z, x, y = coords[i % 8]
            client.commit([{"z": z, "x": x, "y": y, "action": "replace", "data": ov[i]}])
        check(client.info()["head_version"] == 2032, "head 2032 before retention")

        job = client.compact(2032, wait=False)
        for i in range(2032, 2048):
            z, x, y = coords[i % 8]
            v = client.commit([{"z": z, "x": x, "y": y, "action": "replace", "data": ov[i]}])
            assert v == i + 1
        v_extra = client.commit([{"z": coords[0][0], "x": coords[0][1], "y": coords[0][2],
                                   "action": "replace", "data": extra}])
        check(v_extra == 2049, f"extra batch v2049 (got {v_extra})")
        report = client.wait_job(job["job_id"], timeout=180)
        check(report["checkpoint"] == 2032, "http compaction done at 2032")
        print(f"  workload wall time {time.monotonic() - t0:.1f}s; GC reclaimed "
              f"{C.human(report['reclaimed_allocated_bytes'])} in {report['elapsed_seconds']}s")

        # Read the two old snapshots for the first time after compaction.
        ok0 = all(snap0.get_tile(*coords[c]) == base_bodies[c] for c in range(8))
        check(ok0, "remote snapshot v0 correct after compaction")
        ok32 = all(snap32.get_tile(*coords[c]) == ov[c + 24] for c in range(8))
        check(ok32, "remote snapshot v32 correct for all coords after compaction")

        # New snapshots at anchor and later; expired older ones via HTTP 410.
        s_cp = client.open_snapshot(2032)
        check(all(s_cp.get_tile(*coords[c]) == ov[c + 2024] for c in range(8)),
              "remote snapshot v2032 correct")
        s_last = client.open_snapshot(2048)
        check(all(s_last.get_tile(*coords[c]) == ov[2040 + c] for c in range(8)),
              "remote snapshot v2048 correct")
        s_extra = client.open_snapshot(2049)
        check(s_extra.get_tile(*coords[0]) == extra, "remote snapshot v2049 extra correct")
        for sid in (s_cp.id, s_last.id, s_extra.id):
            client.close_snapshot(sid)
        try:
            client.open_snapshot(1)
            check(False, "remote v1 should be expired")
        except Exception as exc:
            check(getattr(exc, "http_status", None) == 410 and exc.code == "version_expired",
                  "remote expired v1 -> 410 version_expired")

        # Disk accounting as a grader would: walk root + the SERVER's open fds.
        disk = measure_workspace_disk(root, pids=[server_pid, os.getpid()])
        total = disk["total_allocated_bytes"]
        print(f"  disk via /proc server pid={server_pid}: "
              f"dir={C.human(disk['directory_allocated_bytes'])} "
              f"deleted-open={C.human(disk['open_deleted_allocated_bytes'])} "
              f"total={C.human(total)} budget={C.human(C.DISK_BUDGET)} "
              f"deleted_fds={disk['open_deleted_fd_count']} live_fds={disk['open_live_fd_count']}")
        check(total <= C.DISK_BUDGET, "HTTP-subprocess workspace <= 32 MiB including server fds",
              C.human(total))

        # Close the long-lived snapshots only after measurement.
        snap0.close()
        snap32.close()
        proc.terminate()
        rc = proc.wait(timeout=20)
        check(rc == 0, f"server SIGTERM exit 0 (rc={rc})")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        log_fh.close()
        shutil.rmtree(work, ignore_errors=True)

    if failures:
        print("FAILURES:", failures)
        return 1
    print("HTTP DISK SCENARIO OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
