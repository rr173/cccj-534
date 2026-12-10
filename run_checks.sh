#!/usr/bin/env bash
# Run the complete verification set for the PMTiles tile editing workspace.
# Exit code 0 only if every suite passes.
set -u
cd "$(dirname "$0")"
export PYTHONPATH="/workspace/python/pmtiles${PYTHONPATH:+:$PYTHONPATH}"

fail=0

echo "#################### 1/4 unit tests (48) ####################"
python3 -m unittest discover -s python/pmtiles/test -p 'test_*.py' || fail=1

echo "#################### 2/4 acceptance scenario (67 checks) ####################"
python3 verify/run_acceptance.py || fail=1

echo "#################### 3/4 crash / reopen recovery (33 checks) ####################"
python3 verify/run_crash.py || fail=1

echo "#################### 4/4 exact 2048x64KiB scenario over HTTP ####################"
python3 verify/run_http_disk.py || fail=1

if [ "$fail" -ne 0 ]; then
  echo "RUN_CHECKS: FAILURES PRESENT"
  exit 1
fi
echo "RUN_CHECKS: ALL SUITES PASSED"
